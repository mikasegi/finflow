<script lang="ts">
    /**
     * Timeline — dual-range year and month filter controls.
     *
     * Renders two range tracks, each with two overlapping <input type="range">
     * elements sharing the same DOM position.  The "start" handle sits below
     * the "end" handle (z-index) so both thumbs are independently grabbable,
     * including when they overlap at the same value.
     *
     * Exposes four $bindable props that +page.svelte reads to filter data:
     *   yearStart / yearEnd   — inclusive year range (2012–2024)
     *   monthStart / monthEnd — inclusive month range (1–12)
     *
     * Year changes trigger an in-memory re-filter on the frontend (instant).
     * Month changes require a full server re-download because the month filter
     * is baked into the DuckDB aggregation — +page.svelte watches for month
     * changes and calls clearAccum() + loadLayer() when they occur.
     */

    const YEAR_MIN = 2012;
    const YEAR_MAX = 2025;
    const YEARS  = Array.from({ length: YEAR_MAX - YEAR_MIN + 1 }, (_, i) => YEAR_MIN + i);
    const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

    let {
        yearStart  = $bindable(2012),
        yearEnd    = $bindable(2024),
        monthStart = $bindable(1),
        monthEnd   = $bindable(12),
    } = $props();

    // Derived fill-bar positions as percentages of the track width.
    const yLo = $derived((yearStart  - YEAR_MIN) / (YEAR_MAX - YEAR_MIN) * 100);
    const yHi = $derived((yearEnd    - YEAR_MIN) / (YEAR_MAX - YEAR_MIN) * 100);
    const mLo = $derived((monthStart - 1) / 11 * 100);
    const mHi = $derived((monthEnd   - 1) / 11 * 100);

    // Clamp handlers prevent the start handle from crossing above end (and vice
    // versa) when the user drags one thumb past the other.
    function clampYearStart() { if (yearStart  > yearEnd)    yearEnd    = yearStart;  }
    function clampYearEnd()   { if (yearEnd    < yearStart)  yearStart  = yearEnd;    }
    function clampMonthStart(){ if (monthStart > monthEnd)   monthEnd   = monthStart; }
    function clampMonthEnd()  { if (monthEnd   < monthStart) monthStart = monthEnd;   }
</script>

<div class="timeline">

    <!-- ── Year track ─────────────────────────────────────────────────────── -->
    <div class="track-row">
        <span class="track-label">Year</span>

        <div class="track-area">
            <!-- Background rail -->
            <div class="rail">
                <div class="rail-fill"
                    style:left="{yLo}%"
                    style:width="{yHi - yLo}%"
                ></div>
            </div>

            <!-- Two overlapping range inputs -->
            <input class="handle" type="range"
                min={YEAR_MIN} max={YEAR_MAX} step="1"
                bind:value={yearStart}
                oninput={clampYearStart}
            />
            <input class="handle end-handle" type="range"
                min={YEAR_MIN} max={YEAR_MAX} step="1"
                bind:value={yearEnd}
                oninput={clampYearEnd}
            />

            <!-- Tick labels -->
            <div class="ticks">
                {#each YEARS as y}
                    <span class:active={y >= yearStart && y <= yearEnd}>{y}</span>
                {/each}
            </div>
        </div>

        <span class="range-readout">{yearStart}&thinsp;—&thinsp;{yearEnd}</span>
    </div>

    <!-- ── Month track ────────────────────────────────────────────────────── -->
    <div class="track-row">
        <span class="track-label">Month</span>

        <div class="track-area">
            <div class="rail">
                <div class="rail-fill"
                    style:left="{mLo}%"
                    style:width="{mHi - mLo}%"
                ></div>
            </div>

            <input class="handle" type="range"
                min="1" max="12" step="1"
                bind:value={monthStart}
                oninput={clampMonthStart}
            />
            <input class="handle end-handle" type="range"
                min="1" max="12" step="1"
                bind:value={monthEnd}
                oninput={clampMonthEnd}
            />

            <div class="ticks">
                {#each MONTHS as m, i}
                    <span class:active={i + 1 >= monthStart && i + 1 <= monthEnd}>{m}</span>
                {/each}
            </div>
        </div>

        <span class="range-readout">{MONTHS[monthStart - 1]}&thinsp;—&thinsp;{MONTHS[monthEnd - 1]}</span>
    </div>

</div>

<style>
    .timeline {
        display: flex;
        flex-direction: column;
        gap: 10px;
        padding: 14px 28px 10px;
        width: 100%;
        box-sizing: border-box;
    }

    /* ── Row ────────────────────────────────────────────────────────────── */
    .track-row {
        display: flex;
        align-items: flex-start;
        gap: 16px;
    }

    .track-label {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.6rem;
        font-weight: 700;
        letter-spacing: 1.2px;
        text-transform: uppercase;
        color: rgba(255, 255, 255, 0.28);
        width: 34px;
        padding-top: 5px;
        flex-shrink: 0;
        text-align: right;
    }

    /* ── Track area (rail + handles + ticks) ────────────────────────────── */
    .track-area {
        flex: 1;
        position: relative;
        /* reserve space for handles (18px) + ticks (18px) */
        padding-bottom: 20px;
    }

    /* ── Rail ───────────────────────────────────────────────────────────── */
    .rail {
        position: absolute;
        top: 8px;           /* vertically centres rail under the handle */
        left: 0;
        right: 0;
        height: 3px;
        background: rgba(255, 255, 255, 0.08);
        border-radius: 2px;
        pointer-events: none;
    }

    .rail-fill {
        position: absolute;
        height: 100%;
        background: rgba(0, 212, 255, 0.55);
        border-radius: 2px;
        transition: left 0.05s, width 0.05s;
    }

    /* ── Handles ────────────────────────────────────────────────────────── */
    .handle {
        position: absolute;
        top: 0;
        left: 0;
        width: 100%;
        height: 19px;
        margin: 0;
        padding: 0;
        background: transparent;
        appearance: none;
        -webkit-appearance: none;
        pointer-events: none;   /* only the thumb is interactive */
        outline: none;
        z-index: 2;
    }
    .end-handle { z-index: 3; } /* end thumb on top so it's grabbable at max */

    /* WebKit thumb */
    .handle::-webkit-slider-thumb {
        appearance: none;
        -webkit-appearance: none;
        pointer-events: all;
        width: 16px;
        height: 16px;
        border-radius: 50%;
        background: #00d4ff;
        border: 2.5px solid rgba(0, 0, 0, 0.6);
        box-shadow: 0 0 0 3px rgba(0, 212, 255, 0.2);
        cursor: grab;
        transition: box-shadow 0.15s;
    }
    .handle::-webkit-slider-thumb:hover {
        box-shadow: 0 0 0 5px rgba(0, 212, 255, 0.3);
    }
    .handle:active::-webkit-slider-thumb {
        cursor: grabbing;
        box-shadow: 0 0 0 6px rgba(0, 212, 255, 0.35);
    }

    /* Firefox thumb */
    .handle::-moz-range-thumb {
        pointer-events: all;
        width: 13px;
        height: 13px;
        border-radius: 50%;
        background: #00d4ff;
        border: 2.5px solid rgba(0, 0, 0, 0.6);
        box-shadow: 0 0 0 3px rgba(0, 212, 255, 0.2);
        cursor: grab;
    }
    .handle::-moz-range-track { background: transparent; }

    /* ── Tick labels ─────────────────────────────────────────────────────── */
    .ticks {
        position: absolute;
        top: 22px;
        left: 0;
        right: 0;
        display: flex;
        justify-content: space-between;
        pointer-events: none;
        user-select: none;
    }

    .ticks span {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.58rem;
        color: rgba(255, 255, 255, 0.2);
        transition: color 0.15s;
        text-align: center;
    }

    .ticks span.active {
        color: rgba(0, 212, 255, 0.75);
        font-weight: 600;
    }

    /* ── Readout ─────────────────────────────────────────────────────────── */
    .range-readout {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.72rem;
        font-weight: 700;
        color: #00d4ff;
        white-space: nowrap;
        padding-top: 3px;
        flex-shrink: 0;
        min-width: 76px;
        text-align: right;
    }
</style>
