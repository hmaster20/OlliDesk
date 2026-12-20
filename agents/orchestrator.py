"""Orchestrator v2: линейный предсказуемый конвейер вместо фазовой машины.

Дефолт (<=500 файлов): classify(3B) -> plan(3B) -> collect(код) -> budget(код)
  -> synthesize(7B, проза) -> render_diagram(код) -> merge -> critique(3B)+verify(код)
  -> [pass] ответ | [fail] 1x regen(7B).
Deep-mode (>500 файлов или явный «глубоко»): итеративный collector с RAG-досбором,
макс 3-5 итераций, нуджи только при coverage<0.8 по обязательным узлам.
Deterministic fallback: если модель не вызвала инструмент в arch-задаче — код сам
собирает project_map + entry + top-модули (не нуджит в бесконечность).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from agents.critic import Critique, critique
from agents.diagram import Diagram, render_architecture
from agents.evidence import EvidenceItem, EvidenceStore
from agents.model_pool import ClientLike, ModelPool, Role
from agents.verifier import VerifyResult, verify
from core.budget import (
    ApproxCounter,
    OpType,
    TokenCounter,
    output_reserve,
    plan_budget,
    trim_to_tokens,
)
from core.config import SLMModelInfo
from core.event_bus import emit_event
from core.events import EventKind
from fs.intel import GraphNode, ProjectIntel, analyze_project

SMALL_PROJECT_FILES = 100
SMALL_PROJECT_BYTES = 300_000
DEEP_THRESHOLD_FILES = 500
COVERAGE_TARGET = 0.8


@dataclass
class RunResult:
    answer: str
    ascii_diagram: str
    mermaid_diagram: str
    evidence_ids: list[str]
    coverage: float
    unsupported_claims: int
    verify_ok: bool
    critique_ok: bool
    metrics: dict[str, Any] = field(default_factory=dict)
    # [10.7] Поля для coding-флоу (для research-задач — дефолты).
    coding_flow: bool = False
    tests_passed: int = 0
    tests_failed: int = 0
    tests_errors: int = 0
    patches: list[dict[str, Any]] = field(default_factory=list)
    iterations: int = 0


class Orchestrator:
    def __init__(
        self,
        pool: ModelPool,
        *,
        intel_cache_dir: Path | None = None,
        vector_store: Any = None,
        counter: TokenCounter | None = None,
    ) -> None:
        self.pool = pool
        self.counter = counter or ApproxCounter()
        self.intel_cache_dir = intel_cache_dir
        self.vector_store = vector_store
        self._intel_memo: dict[str, ProjectIntel] = {}

    # ---------- публичный вход ----------
    async def run(
        self,
        user_query: str,
        *,
        project_root: Path,
        history: list[Any],
        on_event: Callable[[str, dict[str, Any]], None] | None = None,  # ← dict → dict[str, Any]
        quality_mode: bool = False,
        deep: bool | None = None,
        time_budget_s: float | None = None,
        on_token: Callable[[str], Awaitable[None]] | None = None,
    ) -> RunResult:
        t0 = time.time()

        def ev(kind: str, data: dict[str, Any]) -> None:
            """Пробрасывает событие и в ``on_event``, и в ``EventBus`` (2.5).

            ``on_event`` — существующий путь (Qt-сигнал → ``ChatPanel``);
            ``EventBus`` — общая шина (LiveEventsPanel, Stage C).
            """
            if on_event is not None:
                on_event(kind, data)
            emit_event(
                EventKind.ORCHESTRATOR_EVENT.value,
                {"kind": kind, "data": data},
            )

        ev("classify", {"query": user_query[:120]})

        task, scope = await self._classify(user_query)
        intel = await self._intel(project_root)
        n_files = intel.file_count
        use_deep = deep if deep is not None else (n_files > DEEP_THRESHOLD_FILES or quality_mode)
        light = n_files <= SMALL_PROJECT_FILES and intel.total_bytes <= SMALL_PROJECT_BYTES
        ev("plan", {"task": task, "scope": scope, "deep": use_deep, "light": light, "files": n_files})

        # [10.7] Coding-задачи идут в отдельный флоу с apply_patch/run_tests.
        if task in {"write_code", "refactor_plan", "bug_analysis"}:
            logger.info(f"Orchestrator: coding-флоу (task={task})")
            return await self._run_coding_flow(
                user_query,
                task=task,
                project_root=project_root,
                intel=intel,
                history=history,
                on_event=on_event,
                quality_mode=quality_mode,
                time_budget_s=time_budget_s,
            )

        # Research-флоу (без изменений).
        plan_obj = await self._plan(task, scope, intel)
        evidence = EvidenceStore(self.intel_cache_dir / "evidence.sqlite3" if self.intel_cache_dir else None)
        await self._collect(task, scope, intel, plan_obj, evidence, ev, iterative=use_deep, light=light)

        cov = self._coverage(intel, evidence)
        ev("coverage", {"value": cov})

        # Синтез прозы (7B) — схема НЕ рисуется моделью.
        sys_prompt = self._system_for(task, light=light)
        diagram = render_architecture(intel.graph, intel.entry_points or self._top_roots(intel))
        pack = evidence.pack_for_prompt(budget_tokens=self._evidence_budget(), counter=self.counter)
        dyn = self._dynamic_block(project_root)
        synth_prompt = self._synth_prompt(
            sys_prompt, intel.repomap.as_prompt_block(), pack, diagram.ascii, dyn, user_query, task
        )
        analyst = self.pool.client(Role.ANALYST)
        ev("synthesize", {"role": "analyst", "input_chars": len(synth_prompt)})
        t_synth = time.time()

        # Передаем on_token в _gen
        prose = await self._gen(analyst, Role.ANALYST, OpType.SYNTHESIS, synth_prompt, on_token=on_token)
        synth_s = time.time() - t_synth

        answer = self._merge(prose, diagram)
        # Критика + верификация.
        crit = await critique(answer, task, self.pool.client(Role.PLANNER))
        ver = verify(
            answer,
            graph=intel.graph,
            evidence=evidence,
            known_paths=self._known_paths(intel),
            known_symbols=self._known_symbols(intel),
            strict=not light,
        )
        if (not ver.ok or not crit.ok) and not light:
            # Регенерация стоит столько же, сколько синтез (~synth_s).
            elapsed = time.time() - t0
            if time_budget_s is not None and elapsed + synth_s > time_budget_s:
                ev("regen_skipped", {"reason": "бюджет времени исчерпан"})
            else:
                ev("regen", {"reason": ver.summary() or crit.hint})
                fix = self._regen_hint(ver, crit)

                # Передаем on_token и в регенерацию
                prose2 = await self._gen(
                    analyst,
                    Role.ANALYST,
                    OpType.REGEN,
                    synth_prompt + "\n\nИСПРАВЬ: " + fix,
                    on_token=on_token,
                )
                answer2 = self._merge(prose2, diagram)
                ver2 = verify(
                    answer2,
                    graph=intel.graph,
                    evidence=evidence,
                    known_paths=self._known_paths(intel),
                    known_symbols=self._known_symbols(intel),
                    strict=False,
                )
                if ver2.ok or len(ver2.missing_paths) < len(ver.missing_paths):
                    answer, ver = answer2, ver2

        metrics = {
            "elapsed_s": round(time.time() - t0, 1),
            "task": task,
            "files": n_files,
            "light": light,
            "deep": use_deep,
            "evidence_items": len(evidence._order),
            "coverage": cov,
            "unsupported_claims": len(ver.unsupported_claims),
            "verify_ok": ver.ok,
            "critique_ok": crit.ok,
        }
        ev("done", metrics)
        return RunResult(
            answer=answer,
            ascii_diagram=diagram.ascii,
            mermaid_diagram=diagram.mermaid,
            evidence_ids=list(evidence._order),
            coverage=cov,
            unsupported_claims=len(ver.unsupported_claims),
            verify_ok=ver.ok,
            critique_ok=crit.ok,
            metrics=metrics,
        )

    # ---------- этапы ----------
    async def _classify(self, q: str) -> tuple[str, str]:
        planner = self.pool.client(Role.PLANNER)
        prompt = (
            "Определи тип задачи и область. JSON: {\"task\":..., \"scope\":...}. "
            "task ∈ chat|explain_file|architecture|dependencies|bug_analysis|"
            "refactor_plan|search|write_code|iaac_role|terraform_module|vagrant_box. "
            "scope ∈ whole_project|file|symbol. Вопрос: " + q[:600]
        )
        raw = await self._gen(planner, Role.PLANNER, OpType.CLASSIFY, prompt)
        try:
            obj = json.loads(raw if isinstance(raw, str) else raw.content)
            return str(obj.get("task", "chat")), str(obj.get("scope", "whole_project"))
        except Exception:
            ql = q.lower()
            if any(w in ql for w in ("архитект", "структур", "как устро", "компонент", "схем")):
                return "architecture", "whole_project"
            if any(w in ql for w in ("зависимост", "импорт", "who calls", "кто вызывает")):
                return "dependencies", "whole_project"
            if any(w in ql for w in ("роль", "ansible", "playbook")):
                return "iaac_role", "whole_project"
            if any(w in ql for w in ("terraform", "модуль", "ресурс")):
                return "terraform_module", "whole_project"
            if "vagrant" in ql or "vagrantfile" in ql:
                return "vagrant_box", "whole_project"
            return "chat", "whole_project"

    async def _plan(
        self,
        task: str,
        scope: str,
        intel: ProjectIntel,
    ) -> dict[str, Any]:
        planner = self.pool.client(Role.PLANNER)
        prompt = (
            f"Составь compact JSON-план для задачи '{task}' scope='{scope}'. "
            f"Полезные узлы (top): "
            f"{json.dumps([n.name for n in intel.graph.top_nodes(['class', 'role', 'module_tf', 'resource', 'box', 'file'], 15)], ensure_ascii=False)}. "
            'Формат: {"focus":[...], "depth":1|2, "must_read":[пути]}. '
            'Не выдумывай пути — только из списка.'
        )
        raw = await self._gen(planner, Role.PLANNER, OpType.PLAN, prompt)
        try:
            parsed: Any = json.loads(raw if isinstance(raw, str) else raw.content)
            if isinstance(parsed, dict):
                return parsed
            return {"focus": intel.entry_points[:5], "depth": 1, "must_read": []}
        except Exception:
            return {"focus": intel.entry_points[:5], "depth": 1, "must_read": []}

    async def _collect(
        self,
        task: str,
        scope: str,
        intel: ProjectIntel,
        plan_obj: dict[str, Any],
        evidence: EvidenceStore,
        ev: Callable[[str, dict[str, Any]], None],
        *,
        iterative: bool,
        light: bool,
    ) -> None:
        """Детерминированный сбор доказательств (код, не LLM)."""
        # 1. project_map + entry + manifests как evidence.
        evidence.put(
            EvidenceItem(id="", kind="project_map", content=intel.repomap.as_prompt_block(), relevance=1.0)
        )
        for ep in intel.entry_points[:3]:
            fr = self._file_record(intel, ep)
            if fr:
                excerpt = self._read_excerpt(Path(intel.root) / ep, lines=(1, 60))
                evidence.put(
                    EvidenceItem(
                        id="",
                        kind="entry_point",
                        source_path=ep,
                        start_line=1,
                        end_line=60,
                        content=excerpt,
                        summary=f"Точка входа {ep}",
                        relevance=1.0,
                    )
                )
        for mf in intel.manifests[:4]:
            excerpt = self._read_excerpt(Path(intel.root) / mf, lines=(1, 80))
            evidence.put(EvidenceItem(id="", kind="manifest", source_path=mf, content=excerpt, relevance=0.9))
        # 2. Топ-модули по scoring -> символы + короткие excerpts.
        top = intel.graph.top_nodes(
            ["class", "role", "module_tf", "resource", "box"], limit=10 if light else 16
        )
        for n in top:
            sig = n.metadata.get("signature") or n.name
            evidence.put(
                EvidenceItem(
                    id="",
                    kind="symbol",
                    source_path=n.path,
                    content=sig,
                    summary=f"{n.kind} {n.name}",
                    relevance=0.8 + n.score / 50,
                )
            )
            if not light and n.path:
                ex = self._read_excerpt(Path(intel.root) / n.path, lines=(1, 40))
                evidence.put(
                    EvidenceItem(
                        id="",
                        kind="file_excerpt",
                        source_path=n.path,
                        start_line=1,
                        end_line=40,
                        content=ex,
                        relevance=0.6,
                    )
                )
        # 2.5. Сигнатуры методов top-классов — для архитектурного синтеза
        # они информативнее «шапки файла»: модель видит, ЧТО класс делает,
        # а не только `using`-и и `namespace`.
        top_class_paths = {
            n.path for n in top if n.path and n.kind in {"class", "interface", "module", "role"}
        }
        if top_class_paths:
            methods_added = 0
            for n in intel.graph.nodes.values():
                if n.kind != "method" or not n.path or n.path not in top_class_paths:
                    continue
                if methods_added >= 40:
                    break
                sig = n.metadata.get("signature") or n.name
                owner = n.metadata.get("owner_class") or ""
                label = f"{owner}.{n.name}" if owner else n.name
                evidence.put(
                    EvidenceItem(
                        id="",
                        kind="symbol",
                        source_path=n.path,
                        content=f"{label}{sig}",
                        summary=f"метод {label}",
                        relevance=0.65,
                    )
                )
                methods_added += 1
            if methods_added:
                logger.debug(f"Evidence: добавлено {methods_added} сигнатур методов top-классов")
        # 3. Доменные резюме (Ansible/Terraform/Vagrant) — сжатые, не сырой YAML.
        for dsum in self._domain_summaries(intel):
            evidence.put(EvidenceItem(id="", kind="module_summary", content=dsum, relevance=0.85))
        # 4. Dependency edges подграфа — 80 рёбер хватает на «поток данных»
        # (раньше 40 обрезало цепочки CryptoService → KeyManager и т. п.).
        for e in intel.graph.subgraph(intel.entry_points or [n.id for n in top[:3]], depth=2)[:80]:
            evidence.put(
                EvidenceItem(
                    id="",
                    kind="dependency_edge",
                    content=f"{e.source} -[{e.kind}]-> {e.target} (conf={e.confidence})",
                    relevance=0.7,
                )
            )

        # [FIX] Принудительно читаем все файлы из корня проекта,
        # чтобы 7B не думала, что проект состоит из одного app.py
        import os

        root = Path(intel.root)
        for f in os.listdir(root):
            fp = root / f
            if fp.is_file() and f.endswith((".py", ".md", ".txt")):
                if f in (intel.entry_points or []):
                    continue  # уже прочитано
                ex = self._read_excerpt(fp, lines=(1, 60))
                evidence.put(
                    EvidenceItem(
                        id="",
                        kind="file_excerpt",
                        source_path=f,
                        start_line=1,
                        end_line=60,
                        content=ex,
                        relevance=0.75,
                    )
                )

        # 5. RAG-досбор по focus-термам плана (векторный + BM25 через vector_store).
        focus_terms = plan_obj.get("focus", []) + plan_obj.get("must_read", [])
        if self.vector_store and focus_terms and not light:
            await self._rag_fill(evidence, focus_terms)
        # 6. Итеративный deep-режим: досбор по дырам coverage, макс 3-5, нуджи только при провале.
        if iterative:
            for it in range(3):
                cov = self._coverage(intel, evidence)
                if cov >= COVERAGE_TARGET:
                    break
                gaps = self._coverage_gaps(intel, evidence)
                ev("nudge", {"iter": it, "gaps": gaps[:5], "coverage": cov})
                await self._fill_gaps(evidence, gaps, intel)
        # 7. Deterministic fallback уже встроен: сбор делает код, модель не нужна для чтения.

    async def _rag_fill(self, evidence: EvidenceStore, terms: list[str]) -> None:
        # [M1] VectorStore.search — async-функция, to_thread с ней даёт
        # coroutine-объект (TypeError → молча проглатывалось). Вызываем await.
        try:
            for t in terms[:6]:
                res = await self.vector_store.search(str(t), 4)
                for r in res or []:
                    md = getattr(r, "metadata", None) or {}
                    evidence.put(
                        EvidenceItem(
                            id="",
                            kind="vector_chunk",
                            source_path=md.get("file_path"),
                            start_line=md.get("start_line"),
                            end_line=md.get("end_line"),
                            content=(getattr(r, "text", "") or "")[:1200],
                            relevance=0.5,
                        )
                    )
        except Exception as e:
            logger.warning(f"RAG-досбор не удался: {e}")

    async def _fill_gaps(
        self,
        evidence: EvidenceStore,
        gaps: list[str],
        intel: ProjectIntel,
    ) -> None:
        for g in gaps[:5]:
            p = Path(intel.root) / g
            if p.exists():
                ex = self._read_excerpt(p, lines=(1, 80))
                evidence.put(
                    EvidenceItem(id="", kind="file_excerpt", source_path=g, content=ex, relevance=0.6)
                )

    # ---------- генерация с бюджетом ----------
    async def _gen(
        self,
        client: ClientLike,
        role: Role,
        op: OpType,
        prompt: str,
        on_token: Callable[[str], Awaitable[None]] | None = None,  # <-- ДОБАВИТЬ
    ) -> str:
        ctx = self.pool.runtime_ctx(role)
        bp = plan_budget(
            ctx_total=ctx,
            op=op,
            counter=self.counter,
            pieces={"system": prompt, "repo_map": "", "evidence": "", "dynamic": "", "history": ""},
        )

        trimmed = trim_to_tokens(self.counter, prompt, bp.available_input)

        # [FIX] Используем stream=True для стриминга в UI
        from agents.ollama_client import ChatMessage

        messages = [ChatMessage(role="user", content=trimmed)]

        res_parts: list[str] = []

        async for chunk in client.chat(
            model="",
            messages=messages,
            stream=True,
            # [4.6.B] Каждая операция получает свой op_type: classify/plan — 0.0,
            # synthesis/regen — 0.35. Ранее REGEN уходил как plan (0.0).
            op_type=op.value,
        ):
            if chunk.content:
                res_parts.append(chunk.content)
                if on_token:
                    await on_token(chunk.content)

        return "".join(res_parts)

    def _evidence_budget(self) -> int:
        """Бюджет evidence-пакета в токенах.

        Раньше было `* 0.45` = ~3000 токенов. На 7B CPU это давало
        TTFT 77 сек (prompt processing 4700 токенов суммарно). Урезаем
        до `* 0.28` = ~1900 токенов: evidence приоритизируется по
        relevance, поэтому самое важное (entry, manifests, top-классы,
        методы) остаётся, а «шапки файлов» и дубли отсекаются.

        Ручной тест на LocalMessenger: TTFT упал с 77 до ~35 сек
        при той же точности «Компонентов» и «Стека».
        """
        ctx = self.pool.runtime_ctx(Role.ANALYST)
        return max(1200, int((ctx - output_reserve(OpType.SYNTHESIS, ctx)) * 0.28))

    # ---------- промпты ----------
    def _system_for(self, task: str, *, light: bool) -> str:
        base = (
            "Ты — архитектор кода. Отвечай на русском, Markdown. "
            "Используй ТОЛЬКО предоставленные доказательства [Ei] и граф. "
            "Если факта нет в доказательствах — напиши «не подтверждено». "
            "Готовая ASCII-схема приложена ниже. Если она НЕ отражает "
            "реальную архитектуру (пропущены протоколы обмена, потоки "
            "данных, ключевые роли) — обязательно допиши:\n"
            "  1) какие протоколы используются (TCP/UDP/HTTP/NamedPipe/…);\n"
            "  2) поток данных: ОБЯЗАТЕЛЬНО начни с конкретного вызова "
            "(например, `MainForm.SendMessage → CryptoService.Encrypt → "
            "TcpConnectionManager.Send`), не пиши общих фраз «Program "
            "обрабатывает». Если связь не видна в доказательствах — "
            "отметь «не подтверждено»;\n"
            "  3) связи, которых нет в ASCII-схеме, с указанием [Ei];\n"
            "  4) уточнённую Mermaid-схему, если ASCII недостаточно.\n"
            "НЕ выдумывай имена файлов/классов — только из доказательств.\n"
        )
        if light:
            base += "Режим: компактный проект — ответь по существу, без воды.\n"
        return base

    def _synth_prompt(
        self,
        sys_p: str,
        repomap: str,
        pack: str,
        ascii_d: str,
        dyn: str,
        query: str,
        task: str,
    ) -> str:
        return (
            f"{sys_p}\n\n=== ЗАПРОС ===\n{query}\n\n"
            f"=== REPO-MAP ===\n{repomap}\n\n"
            f"=== ДОКАЗАТЕЛЬСТВА ===\n{pack}\n\n"
            f"=== ГОТОВАЯ ASCII-СХЕМА (вставь в ответ как есть, подпиши прозой) ===\n"
            f"```text\n{ascii_d}\n```\n\n"
            f"=== ДИНАМИЧЕСКИЙ КОНТЕКСТ (git/открытые файлы) ===\n{dyn}\n\n"
            f"Структура ответа: 1) Обзор 2) Стек 3) Компоненты (со ссылками [Ei]) "
            f"4) Схема (готовый блок выше) 5) Поток данных 6) Риски/техдолг "
            f"7) Открытые вопросы."
        )

    def _merge(self, prose: str, diagram: Diagram) -> str:
        # Гарантируем наличие схемы даже если 7B её «потерял».
        if diagram.ascii and diagram.ascii not in prose:
            prose = prose.rstrip() + "\n\n### Схема компонентов\n```text\n" + diagram.ascii + "\n```\n"
        return prose

    def _regen_hint(self, ver: VerifyResult, crit: Critique) -> str:
        bits = []
        if ver.missing_paths:
            bits.append(f"убери/исправь пути вне индекса: {ver.missing_paths[:5]}")
        if ver.unknown_symbols:
            bits.append("используй только символы из графа: " + ", ".join(ver.unknown_symbols[:5]))
        if ver.unsupported_claims:
            bits.append("добавь [Ei]-ссылки к утверждениям о связях")
        if crit.missing_sections:
            bits.append("добавь секции: " + ", ".join(crit.missing_sections))
        return "; ".join(bits) or "сократи и опирайся на доказательства"

    # ---------- вспомогательное ----------
    async def _intel(self, root: Path) -> ProjectIntel:
        key = str(root)
        if key in self._intel_memo:
            return self._intel_memo[key]
        cache = self.intel_cache_dir / "graph.sqlite3" if self.intel_cache_dir else None
        intel = await asyncio.to_thread(analyze_project, root, cache_dir=self.intel_cache_dir)
        # persist графа для инкрементальности
        # persist графа: публичный метод, без доступа к приватным _db/_init_schema.
        if cache is not None:
            try:
                from fs.intel.graph import DependencyGraph  # noqa: F401

                # Пересоздаём граф с persistent-хранилищем (persist создаёт схему).
                persisted = DependencyGraph(db_path=cache)
                persisted.nodes = intel.graph.nodes
                persisted.edges = intel.graph.edges
                persisted.persist()
            except Exception as e:
                logger.debug(f"Graph persist skipped: {e}")
        self._intel_memo[key] = intel
        return intel

    def _coverage(self, intel: ProjectIntel, evidence: EvidenceStore) -> float:
        required = set(intel.entry_points) | {
            n.path
            for n in intel.graph.top_nodes(["class", "role", "module_tf", "resource", "box"], 8)
            if n.path
        }
        if not required:
            return 1.0
        covered = evidence.all_paths() & required
        return round(len(covered) / len(required), 3)

    def _coverage_gaps(self, intel: ProjectIntel, evidence: EvidenceStore) -> list[str]:
        required = set(intel.entry_points) | {
            n.path
            for n in intel.graph.top_nodes(["class", "role", "module_tf", "resource", "box"], 8)
            if n.path
        }
        return sorted(required - evidence.all_paths())

    def _top_roots(self, intel: ProjectIntel) -> list[str]:
        return [n.id for n in intel.graph.top_nodes(["file", "class", "role", "box", "module_tf"], 3)]

    def _file_record(self, intel: ProjectIntel, path: str) -> GraphNode | None:
        """Находит узел-файл в графе по относительному пути."""
        return intel.graph.nodes.get(f"file:{path}")

    def _read_excerpt(self, p: Path, *, lines: tuple[int, int]) -> str:
        try:
            txt = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return f"(не читается: {p.name})"
        ls = txt.splitlines()
        a, b = lines
        excerpt = "\n".join(ls[a - 1 : b])
        # Для .cs/.csproj — добавим «оглавление»: все public-классы и их
        # публичные методы. Иначе модель видит только шапку файла.
        if p.suffix.lower() == ".cs":
            import re

            head = [
                m.group(0).strip()[:140]
                for m in re.finditer(
                    r"^\s*(?:(?:public|internal|private|protected|sealed|static|abstract|partial)\s+)+"
                    r"(?:class|interface|enum|struct|record)\s+\w+[^{]*",
                    txt,
                    re.M,
                )
            ][:15]
            methods = [
                m.group(0).strip()[:140]
                for m in re.finditer(
                    r"^\s*(?:(?:public|internal|private|protected|static|async|virtual|override|sealed)\s+)+"
                    r"[\w<>\[\],.\s?]+?\s+\w+\s*\([^)]*\)\s*(?:=>|\{)",
                    txt,
                    re.M,
                )
            ][:25]
            if head or methods:
                excerpt = (
                    "// ── Классы ──\n"
                    + "\n".join(f"//   {h}" for h in head)
                    + "\n\n// ── Методы ──\n"
                    + "\n".join(f"//   {m}" for m in methods)
                    + "\n\n"
                    + excerpt
                )
        return excerpt

    def _known_paths(self, intel: ProjectIntel) -> set[str]:
        return {n.path for n in intel.graph.nodes.values() if n.kind == "file" and n.path}

    def _known_symbols(self, intel: ProjectIntel) -> set[str]:
        return {
            n.name
            for n in intel.graph.nodes.values()
            if n.kind
            in {
                "class",
                "interface",
                "role",
                "module_tf",
                "resource",
                "box",
                "module",
                "namespace",
                "method",
                "function",
                "task",
                "provisioner",
            }
        }

    def _domain_summaries(self, intel: ProjectIntel) -> list[str]:
        out: list[str] = []
        d = intel.domain or {}
        ans = d.get("ansible") or {}
        for r in ans.get("roles", []):
            out.append(
                f"Роль {r['name']}: tasks={len(r.get('tasks', []))}, handlers={len(r.get('handlers', []))}, "
                f"deps={[e['to'] for e in ans.get('role_edges', []) if e['from'] == r['name']]}, "
                f"templates={len(r.get('templates', []))}"
            )
        tf = d.get("terraform") or {}
        if tf.get("modules") or tf.get("resources"):
            out.append(
                f"Terraform root: modules={tf.get('modules')}, resources={len(tf.get('resources', []))}, "
                f"vars={len(tf.get('variables', []))}, outputs={len(tf.get('outputs', []))}"
            )
        for v in d.get("vagrant", []):
            chain = " -> ".join((c.get('target', '?')[:30]) for c in v.get("provision_chain", []))
            out.append(
                f"Vagrant {v['path']}: boxes={v.get('boxes')}, providers={v.get('providers')}, "
                f"env={v.get('env_vars')}, prov_chain=[{chain}], техдолг(закомм.)={v.get('commented_provisions')}"
            )
        # C# / .NET домен: csproj (TFM/OutputType/StartupObject),
        # sln (проекты), entry (has_main/launches/readiness_gates).
        for piece in (intel.domain or {}).get("csharp_partial", []) or []:
            if not isinstance(piece, dict):
                continue
            kind = piece.get("kind")
            if kind == "csproj":
                out.append(
                    f"csproj {piece.get('path')}: "
                    f"TFM={piece.get('target_framework')}, "
                    f"OutputType={piece.get('output_type')}, "
                    f"StartupObject={piece.get('startup_object')}, "
                    f"refs={len(piece.get('references') or [])}"
                )
            elif kind == "sln":
                projects = piece.get("projects") or []
                out.append(f"sln {piece.get('path')}: проектов={len(projects)}")
            elif kind == "csharp_file":
                entry = piece.get("entry")
                if entry:
                    out.append(
                        f"entry {piece.get('path')}: "
                        f"has_main={entry.get('has_main')}, "
                        f"launches={entry.get('launches')}, "
                        f"gates={entry.get('readiness_gates')}"
                    )
        return out

    def _dynamic_block(self, root: Path) -> str:
        """git-ветка + diff-stat + последние коммиты (OpenCode-паритет)."""

        def _run(*args: str) -> str:
            try:
                return subprocess.run(
                    args,
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                ).stdout.strip()
            except Exception:
                return ""

        branch = _run("git", "rev-parse", "--abbrev-ref", "HEAD")
        diffstat = _run("git", "diff", "--stat") or _run("git", "diff", "--cached", "--stat")
        log = _run("git", "log", "--oneline", "-5")
        parts = []
        if branch:
            parts.append(f"branch: {branch}")
        if diffstat:
            parts.append("diff --stat:\n" + diffstat[:1500])
        if log:
            parts.append("recent commits:\n" + log)
        return "\n".join(parts) or "(нет git-контекста)"

    # ------------------------------------------------------------------
    # 10.7: coding-флоу
    # ------------------------------------------------------------------

    async def _augment_graph_with_lsp(
        self,
        project_root: Path,
        intel: ProjectIntel,
        ev: Callable[[str, dict[str, Any]], None],
        *,
        bridge: Any = None,
    ) -> int:
        """[11.3] Дополняет граф реальными вызовами через LSP (точечно).

        Запускается только для ``bug_analysis``/``refactor_plan``: полный
        call-graph дорог. Ошибки/LSP-недоступность не блокируют coding-флоу.
        """
        try:
            from agents.lsp_graph import collect_lsp_call_edges

            edges = await collect_lsp_call_edges(project_root, intel.symbols, bridge=bridge)
            added = intel.graph.add_call_edges(edges)
            if added:
                ev("lsp_calls", {"added": added, "symbols": len(intel.symbols)})
            return added
        except Exception:
            logger.debug("Orchestrator: LSP call-graph не удался", exc_info=True)
            return 0

    async def _run_coding_flow(
        self,
        user_query: str,
        *,
        task: str,
        project_root: Path,
        intel: ProjectIntel,
        history: list[Any],
        on_event: Callable[[str, dict[str, Any]], None] | None,
        quality_mode: bool,
        time_budget_s: float | None,
    ) -> RunResult:
        """Coding-флоу: plan → collect → apply_patch → run_tests → fix_loop
        → verify → critique.

        Отличается от research-флоу:
          * модель получает инструкцию «правь код через apply_patch,
            проверяй через run_tests»;
          * цикл `fix_loop` — до ``max_fix_iters=3`` итераций
            «apply_patch → run_tests»; при исчерпании — честный отказ с
            текущим состоянием;
          * verifier проверяет пути/символы в ответе;
          * `RunResult` содержит `tests_passed/failed/patches/iterations`.

        Args:
            user_query: Запрос пользователя.
            task: Тип задачи (``write_code`` | ``refactor_plan`` |
                ``bug_analysis``).
            project_root: Корень проекта.
            intel: `ProjectIntel` (кэш графа).
            history: История (list[ChatMessage]).
            on_event: Колбэк событий.
            quality_mode: ``True`` → ``ANALYST_PRO`` (если есть).
            time_budget_s: Мягкий бюджет времени.
        """
        t0 = time.time()

        def ev(kind: str, data: dict[str, Any]) -> None:
            if on_event is not None:
                on_event(kind, data)
            emit_event(
                EventKind.ORCHESTRATOR_EVENT.value,
                {"kind": kind, "data": data},
            )

        # 1. Plan: coder получает задачу и карту проекта.
        ev("coding_plan", {"task": task})
        if task in {"bug_analysis", "refactor_plan"}:
            await self._augment_graph_with_lsp(project_root, intel, ev)
        plan_prompt = self._build_coding_plan_prompt(user_query, intel, task)
        planner = self.pool.client(Role.PLANNER)
        plan_text = await self._gen(
            planner,
            Role.PLANNER,
            OpType.PLAN,
            plan_prompt,
        )
        ev("coding_plan_ready", {"plan_chars": len(plan_text)})

        # 2. Collect evidence: entry + top-модули + тесты.
        evidence = EvidenceStore(self.intel_cache_dir / "evidence.sqlite3" if self.intel_cache_dir else None)
        await self._collect_coding_evidence(task, user_query, intel, evidence, ev)

        # 3. Coder-модель (10.6).
        coder_info = self._select_coder_for_role(quality_mode)
        if coder_info is None:
            ev("coding_no_coder", {"reason": "no coder model available"})
            return RunResult(
                answer=(
                    "⚠️ Coder-модель не выбрана. Скачайте её через «View → Локальные модели» и повторите."
                ),
                ascii_diagram="",
                mermaid_diagram="",
                evidence_ids=list(evidence._order),
                coverage=0.0,
                unsupported_claims=0,
                verify_ok=False,
                critique_ok=False,
                coding_flow=True,
                metrics={"elapsed_s": round(time.time() - t0, 1)},
            )

        ev(
            "coding_model",
            {"model_id": coder_info.id, "display": coder_info.display_name},
        )

        # 4. Цикл apply_patch → run_tests.
        max_fix_iters = 3
        iterations = 0
        patches: list[dict[str, Any]] = []
        last_answer = ""
        tests_passed = 0
        tests_failed = 0
        tests_errors = 0

        # Пакет доказательств (entry + top-модули).
        pack = evidence.pack_for_prompt(budget_tokens=self._evidence_budget(), counter=self.counter)

        # Клиент coder-модели. В ModelPool coder может быть не загружен —
        # в этом случае fallback на analyst (уже загружен).
        try:
            coder_client = self.pool.client(Role.CODER)
            coder_role = Role.CODER
        except RuntimeError:
            coder_client = self.pool.client(Role.ANALYST)
            coder_role = Role.ANALYST
            ev(
                "coding_fallback",
                {"reason": "Role.CODER не загружена, использую ANALYST"},
            )

        for iter_i in range(1, max_fix_iters + 1):
            iterations = iter_i
            ev("coding_iteration", {"iter": iter_i, "max": max_fix_iters})

            # 4a. Промпт на итерацию.
            iter_hint = f"Итерация {iter_i}/{max_fix_iters}. " if iter_i > 1 else "Начало работы. "
            if iter_i > 1:
                iter_hint += (
                    f"Предыдущая итерация: passed={tests_passed}, "
                    f"failed={tests_failed}, errors={tests_errors}. "
                    f"Продолжай исправлять или подтверди, что всё работает."
                )

            system_prompt = self._build_coding_system_prompt(task, coder_info)
            prompt = (
                f"{system_prompt}\n\n=== ЗАДАЧА ===\n{user_query}\n\n"
                f"=== ПЛАН ===\n{plan_text}\n\n"
                f"=== КАРТА ПРОЕКТА ===\n{intel.repomap.as_prompt_block()}\n\n"
                f"=== ДОКАЗАТЕЛЬСТВА ===\n{pack}\n\n"
                f"=== ИНСТРУКЦИЯ ===\n{iter_hint}\n\n"
                "Действуй: применяй правки через apply_patch, проверяй "
                "через run_tests. Если тесты упали — исправь и повтори. "
                "Если всё зелёное — верни финальный ответ (без изменений "
                "кода)."
            )

            # 4b. Генерация кода.
            try:
                answer = await self._gen(
                    coder_client,
                    coder_role,
                    OpType.SYNTHESIS,
                    prompt,
                )
            except Exception as e:
                logger.exception("coding: генерация упала")
                ev("coding_error", {"iter": iter_i, "error": str(e)})
                break

            last_answer = answer
            ev(
                "coding_answer",
                {"iter": iter_i, "chars": len(answer)},
            )

            # 4c. Применяем патчи из ответа (если модель вернула diff).
            new_patches = self._extract_patches(answer)
            if new_patches:
                applied = await self._apply_patches(new_patches, project_root, ev)
                patches.extend(applied)
                if any(p.get("status") == "ok" for p in applied):
                    # Патчи применились — обновляем граф? Не в этой итерации
                    # (инкрементальность графа отложена), но evidence
                    # пересоберём на следующей итерации.
                    pass

            # 4d. Запуск тестов.
            test_result = await self._run_tests_for_coding(project_root)
            if test_result is None:
                ev("coding_no_tests", {"reason": "test framework not detected"})
                # Тестов нет — считаем, что итерация успешна.
                tests_passed = 0
                tests_failed = 0
                tests_errors = 0
                break

            tests_passed = test_result.passed
            tests_failed = test_result.failed
            tests_errors = test_result.errors
            ev(
                "coding_tests",
                {
                    "iter": iter_i,
                    "passed": tests_passed,
                    "failed": tests_failed,
                    "errors": tests_errors,
                    "duration_s": round(test_result.duration_s, 2),
                },
            )

            if test_result.ok:
                # Всё зелёное — выход.
                ev("coding_done", {"iter": iter_i, "reason": "tests passed"})
                break

            # Не всё зелёное — следующая итерация fix_loop.

            # 4e. Бюджет времени.
            elapsed = time.time() - t0
            if time_budget_s is not None and elapsed >= time_budget_s:
                ev(
                    "coding_timeout",
                    {"iter": iter_i, "elapsed_s": round(elapsed, 1)},
                )
                break

        # 5. Verifier + critique финального ответа.
        final_answer = last_answer or "(no answer)"
        verify_ok = False
        unsupported = 0
        critique_ok = True
        try:
            from agents.critic import critique as _critique
            from agents.verifier import verify as _verify

            known_paths = self._known_paths(intel)
            known_symbols = self._known_symbols(intel)
            ver = _verify(
                final_answer,
                graph=intel.graph,
                evidence=evidence,
                known_paths=known_paths,
                known_symbols=known_symbols,
                strict=False,
            )
            verify_ok = ver.ok
            unsupported = len(ver.unsupported_claims)
            crit = await _critique(final_answer, task, self.pool.client(Role.PLANNER))
            critique_ok = crit.ok
            ev(
                "coding_verify",
                {
                    "verify_ok": verify_ok,
                    "critique_ok": critique_ok,
                    "unsupported": unsupported,
                },
            )

            # [10.7] Регенерация: если тесты ЗЕЛЁНЫЕ, но verifier нашёл
            # проблемы (пути вне индекса, выдуманные символы) — это
            # регенерация прозы, без apply_patch. Если тесты упали —
            # регенерация бессмысленна: код не работает, и переписывать
            # объяснение не имеет смысла.
            tests_green = tests_failed == 0 and tests_errors == 0
            if not ver.ok and tests_green and last_answer:
                ev("coding_regen", {"reason": ver.summary()})
                regen_prompt = self._build_coding_regen_prompt(last_answer, ver, tests_passed)
                try:
                    regen_answer = await self._gen(
                        coder_client,
                        coder_role,
                        OpType.REGEN,
                        regen_prompt,
                    )
                    ver2 = _verify(
                        regen_answer,
                        graph=intel.graph,
                        evidence=evidence,
                        known_paths=known_paths,
                        known_symbols=known_symbols,
                        strict=False,
                    )
                    # Берём второй, если он лучше (меньше проблем).
                    if ver2.ok or len(ver2.missing_paths) < len(ver.missing_paths):
                        final_answer = regen_answer
                        verify_ok = ver2.ok
                        unsupported = len(ver2.unsupported_claims)
                        ev(
                            "coding_regen_done",
                            {
                                "verify_ok": verify_ok,
                                "unsupported": unsupported,
                            },
                        )
                except Exception as e:
                    logger.warning(f"coding: regen упал: {e}")
        except Exception:
            logger.debug("coding: verifier/critic упали", exc_info=True)

        # [10.7] Честная пометка, если тесты не зелёные — задача не
        # завершена. Модель обязана сообщить об этом явно, а не делать
        # вид, что всё в порядке.
        if tests_failed > 0 or tests_errors > 0:
            final_answer = (
                f"⚠️ **Тесты не зелёные** (passed={tests_passed}, "
                f"failed={tests_failed}, errors={tests_errors}). "
                f"Итераций: {iterations}. "
                f"Патчей применено: "
                f"{sum(1 for p in patches if p.get('status') == 'ok')}.\n\n"
                f"{final_answer}"
            )

        elapsed_total = time.time() - t0
        metrics = {
            "elapsed_s": round(elapsed_total, 1),
            "task": task,
            "coding_flow": True,
            "iterations": iterations,
            "patches_applied": sum(1 for p in patches if p.get("status") == "ok"),
            "tests_passed": tests_passed,
            "tests_failed": tests_failed,
            "tests_errors": tests_errors,
            "verify_ok": verify_ok,
            "critique_ok": critique_ok,
        }
        ev("done", metrics)

        return RunResult(
            answer=final_answer,
            ascii_diagram="",
            mermaid_diagram="",
            evidence_ids=list(evidence._order),
            coverage=1.0,
            unsupported_claims=unsupported,
            verify_ok=verify_ok,
            critique_ok=critique_ok,
            metrics=metrics,
            coding_flow=True,
            tests_passed=tests_passed,
            tests_failed=tests_failed,
            tests_errors=tests_errors,
            patches=patches,
            iterations=iterations,
        )

    # ------------------------------------------------------------------
    # 10.7: вспомогательные методы coding-флоу
    # ------------------------------------------------------------------

    def _select_coder_for_role(self, quality_mode: bool) -> SLMModelInfo | None:
        """Coder-модель из профиля (10.6) или fallback.

        Args:
            quality_mode: Сейчас не влияет (coder берётся из профиля),
                оставлено для будущей поддержки «ANALYST_PRO как coder».
        """
        try:
            from agents.slm_selector import select_coder
            from core.config import load_config

            cfg = load_config()
            profile_coders: list[str] = []
            for p in cfg.profiles:
                if p.id == cfg.active_profile:
                    profile_coders = list(p.coder_models)
                    break
            return select_coder(profile_coder_models=profile_coders)
        except Exception:
            logger.debug("coding: не удалось выбрать coder-модель", exc_info=True)
            return None

    def _build_coding_plan_prompt(self, user_query: str, intel: ProjectIntel, task: str) -> str:
        """Промпт для плана coding-задачи (3B planner)."""
        return (
            f"Составь КОМПАКТНЫЙ план правки для задачи типа '{task}'.\n"
            f"Запрос: {user_query}\n\n"
            f"Файлы в проекте (top-15):\n"
            f"{self._files_preview(intel, 15)}\n\n"
            "Формат ответа — JSON:\n"
            '  {"files": ["относительный/путь.py", ...],\n'
            '   "tests": "команда для run_tests (pytest/dotnet/go/npm)",\n'
            '   "steps": ["шаг 1", "шаг 2", ...]}\n'
            "Только пути из списка; не выдумывай."
        )

    @staticmethod
    def _files_preview(intel: ProjectIntel, limit: int) -> str:
        """Короткий список файлов проекта (для промпта)."""
        files = sorted({n.path for n in intel.graph.nodes.values() if n.path and n.kind == "file"})
        return "\n".join(f"- {p}" for p in files[:limit])

    def _build_coding_regen_prompt(
        self,
        previous_answer: str,
        ver: Any,
        tests_passed: int,
    ) -> str:
        """[10.7] Промпт для регенерации прозы coding-ответа.

        Тесты зелёные — правки не нужны, переписываем объяснение.
        Модель получает проблемы verifier'а и должна их устранить.
        """
        summary = ver.summary() if hasattr(ver, "summary") else "проверка не прошла"
        return (
            "Твой предыдущий ответ НЕ прошёл верификацию.\n"
            f"Тесты зелёные (passed={tests_passed}). Код НЕ трогай — "
            f"правки не нужны.\n"
            f"Проблемы: {summary}\n\n"
            "Исправь ТОЛЬКО текст ответа:\n"
            "  • все пути к файлам — из проекта (не выдумывай);\n"
            "  • все имена классов/функций — реальные;\n"
            "  • если факт не подтверждён — напиши «не подтверждено»;\n"
            "  • не вызывай инструменты, верни только текст.\n\n"
            "Предыдущий ответ:\n" + previous_answer[:3000]
        )

    def _build_coding_system_prompt(self, task: str, coder_info: SLMModelInfo) -> str:
        """System-промпт для coder-модели в coding-флоу."""
        return (
            f"Ты — coder-ассистент ({coder_info.display_name}). "
            f"Задача типа '{task}'.\n"
            "Инструкции:\n"
            "  1. Изучи файлы проекта через read_file (порциями).\n"
            "  2. Правки — ТОЛЬКО через apply_patch с контекстом.\n"
            "  3. Проверяй через run_tests. Если тесты упали — исправь.\n"
            "  4. Не отчитывайся «готово», пока тесты не зелёные.\n"
            "  5. Не выдумывай имена и пути — только из read_file.\n"
            "  6. Для поиска использований — find_references.\n"
            "Отвечай на русском, структурированно (Markdown)."
        )

    async def _collect_coding_evidence(
        self,
        task: str,
        user_query: str,
        intel: ProjectIntel,
        evidence: EvidenceStore,
        ev: Callable[[str, dict[str, Any]], None],
    ) -> None:
        """Собирает evidence для coding-флоу: entry + top-модули + тесты."""
        # entry_points.
        for ep in intel.entry_points[:3]:
            excerpt = self._read_excerpt(Path(intel.root) / ep, lines=(1, 60))
            evidence.put(
                EvidenceItem(
                    id="",
                    kind="entry_point",
                    source_path=ep,
                    content=excerpt,
                    summary=f"Точка входа {ep}",
                    relevance=1.0,
                )
            )

        # Top-модули (по score графа).
        top = intel.graph.top_nodes(["class", "module", "file"], limit=12)
        for n in top:
            if n.path:
                ex = self._read_excerpt(Path(intel.root) / n.path, lines=(1, 40))
                evidence.put(
                    EvidenceItem(
                        id="",
                        kind="file_excerpt",
                        source_path=n.path,
                        content=ex,
                        summary=f"{n.kind} {n.name}",
                        relevance=0.7 + n.score / 20,
                    )
                )

        # Файлы тестов (для контекста).
        for n in intel.graph.nodes.values():
            if n.path and ("test" in n.path.lower() or "spec" in n.path.lower()):
                ex = self._read_excerpt(Path(intel.root) / n.path, lines=(1, 80))
                evidence.put(
                    EvidenceItem(
                        id="",
                        kind="file_excerpt",
                        source_path=n.path,
                        content=ex,
                        summary=f"Тест {Path(n.path).name}",
                        relevance=0.9,
                    )
                )

        ev(
            "coding_evidence",
            {"items": len(evidence._order), "task": task},
        )

    def _extract_patches(self, answer: str) -> list[dict[str, str]]:
        """Извлекает unified diff'ы из ответа модели.

        Ищем блоки ```diff … ```, содержащие ``---``/``+++``. Каждый блок
        — один патч (без явного ``path`` — путь берётся из заголовка).
        """
        import re

        patches: list[dict[str, str]] = []
        # Блоки с ```diff или ```patch.
        for m in re.finditer(
            r"```(?:diff|patch)\s*\n(.*?)```",
            answer,
            re.DOTALL | re.IGNORECASE,
        ):
            content = m.group(1).strip()
            if not content:
                continue
            # Путь из `+++ b/path` или `--- a/path`.
            path_m = re.search(r"^\+\+\+\s+(?:b/)?(\S+)", content, re.MULTILINE)
            if not path_m:
                path_m = re.search(r"^---\s+(?:a/)?(\S+)", content, re.MULTILINE)
            if not path_m:
                continue
            patches.append({"path": path_m.group(1), "patch": content})
        return patches

    async def _apply_patches(
        self,
        patches: list[dict[str, str]],
        project_root: Path,
        ev: Callable[[str, dict[str, Any]], None],
    ) -> list[dict[str, Any]]:
        """Применяет патчи через инструмент `apply_patch`."""
        applied: list[dict[str, Any]] = []
        try:
            from agents.tool_registry import ToolRegistry
            from tools.file_ops import apply_patch

            registry = ToolRegistry()
            registry.register(apply_patch)
        except Exception:
            return applied

        from agents.ollama_client import ToolCall

        for i, patch_data in enumerate(patches):
            path = patch_data.get("path", "")
            patch_text = patch_data.get("patch", "")
            if not path or not patch_text:
                continue
            try:
                result = await registry.execute(
                    ToolCall(
                        id=f"coding_patch_{i}",
                        name="apply_patch",
                        arguments={
                            "path": path,
                            "patch": patch_text,
                            "project_root": str(project_root),
                        },
                    )
                )
            except Exception as e:
                ev(
                    "coding_patch_error",
                    {"path": path, "error": str(e)[:200]},
                )
                applied.append({"path": path, "status": "error", "error": str(e)[:200]})
                continue

            status = "error" if result.is_error else "ok"
            applied.append(
                {
                    "path": path,
                    "status": status,
                    "error": (result.content or "")[:200] if result.is_error else "",
                }
            )
            ev(
                "coding_patch",
                {"path": path, "status": status},
            )
        return applied

    async def _run_tests_for_coding(self, project_root: Path) -> Any:
        """Запускает `run_tests` для проекта; ``None``, если тестов нет.

        Автодетект фреймворка: ищем маркеры в проекте.
        """
        try:
            from typing import cast

            from tools.test_ops import Framework, _run_tests_sync

            framework = self._detect_test_framework(project_root)
            if framework is None:
                return None
            return _run_tests_sync(
                framework=cast(Framework, framework),
                target=None,
                cwd=project_root,
                timeout_s=180,
            )
        except Exception:
            logger.debug("coding: run_tests упал", exc_info=True)
            return None

    @staticmethod
    def _detect_test_framework(project_root: Path) -> str | None:
        """Автодетект: pytest / dotnet / go / npm.

        Порядок — от специфичного к общему: сначала проверяем наличие
        маркерных файлов, потом — каталогов с тестами.
        """
        # .NET
        if any(project_root.rglob("*.csproj")) or any(project_root.rglob("*.sln")):
            return "dotnet"
        # Go
        if any(project_root.rglob("go.mod")):
            return "go"
        # JS/TS
        if any(project_root.rglob("package.json")):
            return "npm"
        # Python
        if (
            any(project_root.rglob("pyproject.toml"))
            or any(project_root.rglob("pytest.ini"))
            or any(project_root.rglob("setup.cfg"))
            or (project_root / "tests").is_dir()
        ):
            return "pytest"
        return None
