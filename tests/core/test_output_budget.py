"""4.6.E: единый контур output-бюджета (`max_tokens`)."""

from __future__ import annotations

from core.budget import (
    OUTPUT_CAP,
    OUTPUT_RESERVE,
    SAFETY_TOKENS,
    ApproxCounter,
    OpType,
    output_cap,
    output_reserve,
    plan_budget,
)


class TestOutputTables:
    def test_every_op_has_cap_and_reserve(self) -> None:
        assert set(OUTPUT_CAP) == set(OpType)
        assert set(OUTPUT_RESERVE) == set(OpType)

    def test_reserve_covers_cap_plus_safety(self) -> None:
        for op in OpType:
            assert OUTPUT_RESERVE[op] >= OUTPUT_CAP[op] + SAFETY_TOKENS

    def test_cap_values_positive(self) -> None:
        assert all(cap > 0 for cap in OUTPUT_CAP.values())

    def test_output_cap_lookup(self) -> None:
        assert output_cap("synthesis", 1) == OUTPUT_CAP[OpType.SYNTHESIS]
        assert output_cap("unknown", 7) == 7
        assert output_cap(None, 9) == 9


class TestOutputReserve:
    def test_clamped_to_half_window(self) -> None:
        # 4k-окно: табличный резерв synthesis (cap + safety) больше половины,
        # поэтому ограничиваем его, иначе под промпт не останется места.
        assert OUTPUT_RESERVE[OpType.SYNTHESIS] > 4096 // 2
        assert output_reserve(OpType.SYNTHESIS, 4096) == 2048

    def test_uses_table_on_large_window(self) -> None:
        assert output_reserve(OpType.CLASSIFY, 32768) == OUTPUT_RESERVE[OpType.CLASSIFY]

    def test_never_negative(self) -> None:
        assert output_reserve(OpType.SYNTHESIS, 0) >= 1


class TestPlanBudget:
    def test_available_input_leaves_room_for_output(self) -> None:
        bp = plan_budget(
            ctx_total=8192,
            op=OpType.SYNTHESIS,
            counter=ApproxCounter(),
            pieces={"system": "x", "evidence": "y"},
        )
        assert bp.output_reserve == output_reserve(OpType.SYNTHESIS, 8192)
        assert bp.output_reserve >= OUTPUT_CAP[OpType.SYNTHESIS]
        assert bp.available_input == 8192 - bp.output_reserve
        assert bp.available_input > 0

    def test_small_window_still_has_input(self) -> None:
        bp = plan_budget(
            ctx_total=4096,
            op=OpType.SYNTHESIS,
            counter=ApproxCounter(),
            pieces={"system": "x"},
        )
        assert bp.available_input == 2048
        assert bp.fits()
