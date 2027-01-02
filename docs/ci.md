# CI Integration

The suite runs in GitHub Actions (see `action.yml`). The contract is unchanged
by the ergonomics work: results are written as `<suite>_base.json` and
`<suite>_cand.json` pairs into a results directory, and `compare_results.py`
consolidates every pair into one Markdown report + summary.

## Use as a GitHub Action

Run benchmarks in a matrix, then consolidate with the reporting action.

### Example workflow (PR regression testing)

```yaml
jobs:
  benchmark:
    runs-on: ubuntu-24.04-arm
    strategy:
      fail-fast: false
      matrix:
        rate_control: [abr, vbr, cbr]
    steps:
      - name: Checkout Candidate
        uses: actions/checkout@v4
        with:
          path: candidate
      - name: Build Candidate
        run: |
          cd candidate
          meson setup build_cand --buildtype=release
          ninja -C build_cand
      - name: Determine Baseline SHA
        id: baseline-sha
        run: |
          if [ "${{ github.event_name }}" == "push" ]; then
            echo "sha=${{ github.sha }}" >> $GITHUB_OUTPUT
          else
            echo "sha=${{ github.event.pull_request.base.sha }}" >> $GITHUB_OUTPUT
          fi
      - name: Checkout Baseline
        uses: actions/checkout@v4
        with:
          ref: ${{ steps.baseline-sha.outputs.sha }}
          path: baseline
      - name: Build Baseline
        run: |
          cd baseline
          meson setup build_base --buildtype=release
          ninja -C build_base
      - name: Run Benchmark (Baseline)
        uses: nschimme/faac-benchmark@master
        with:
          faac-bin: ./baseline/build_base/frontend/faac
          libfaac-so: ./baseline/build_base/libfaac/libfaac.so
          rate-control: ${{ matrix.rate_control }}
          run-name: faac_${{ matrix.rate_control }}_base
          output-json: ./results/faac_${{ matrix.rate_control }}_base.json
      - name: Run Benchmark (Candidate)
        uses: nschimme/faac-benchmark@master
        with:
          faac-bin: ./candidate/build_cand/frontend/faac
          libfaac-so: ./candidate/build_cand/libfaac/libfaac.so
          rate-control: ${{ matrix.rate_control }}
          run-name: faac_${{ matrix.rate_control }}_cand
          output-json: ./results/faac_${{ matrix.rate_control }}_cand.json
      - name: Generate Per-Rate Control Report
        uses: nschimme/faac-benchmark/report@master
        with:
          results-path: ./results
          report-output: report_${{ matrix.rate_control }}.md
          summary-output: summary_${{ matrix.rate_control }}.md
          cases-output: cases_${{ matrix.rate_control }}.md
      - name: Upload Results
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: results-${{ matrix.rate_control }}
          path: |
            results/*.json
            report_${{ matrix.rate_control }}.md
            cases_${{ matrix.rate_control }}.md

  report:
    needs: benchmark
    runs-on: ubuntu-24.04-arm
    if: always()
    permissions:
      pull-requests: write
    steps:
      - name: Download all results
        uses: actions/download-artifact@v4
        with:
          path: results
          pattern: results-*
          merge-multiple: true
      - name: Generate Report
        uses: nschimme/faac-benchmark/report@master
        with:
          results-path: ./results
          base-sha: ${{ github.event.pull_request.base.sha }}
          cand-sha: ${{ github.event.pull_request.head.sha }}
      - name: Post Summary to PR
        if: github.event_name == 'pull_request'
        shell: bash
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
        run: gh pr comment ${{ github.event.pull_request.number }} --body-file summary.md
```

### Action: `nschimme/faac-benchmark`

Runs the encoding benchmark and MOS computation for a single configuration. Each invocation automatically generates a high-signal job summary (Code Footprint, MOS, Bitrate Accuracy/Bias, Throughput, Decode status, and per-scenario breakdown) and writes it to the job's **GitHub Step Summary** tab via `render_job_summary.py`.

| Input | Description | Required | Default |
| :--- | :--- | :---: | :--- |
| `faac-bin` | Path to the `faac` binary. | Yes | |
| `libfaac-so` | Path to the `libfaac.so` library. | Yes | |
| `run-name` | Identifier for this run (e.g. `amd64_abr_base`). | Yes | |
| `rate-control` | Rate control mode: `abr`, `vbr` (`-q` from each scenario's `vbr_q`) or `cbr` (`-b` plus `--cbr`). Scenarios pass no `--object-type` (except the [xHE-AAC ones](benchmarking.md#xhe-aac-scenarios)), so libfaac AUTO picks LC or HE per rung; the recorded `object_type` says which. | No | `abr` |
| `output-json` | Path where the result JSON should be saved. | Yes | |
| `coverage` | Percentage of dataset to cover (1-100). | No | `100` |
| `skip-mos` | Skip perceptual quality (MOS) computation. | No | `false` |
| `sha` | Commit SHA to associate with these results. | No | `${{ github.sha }}` |
| `scenarios` | Comma-separated scenarios or rate families (e.g. `16k_mono_20k,44k1_stereo`). | No | |
| `include-tests` | Comma-separated include globs (e.g. `TCD_*`). | No | |
| `exclude-tests` | Comma-separated exclude globs. | No | |
| `gate` | Use the fixed gate clip subset (`config.GATE_CLIPS`). | No | `false` |
| `build-dir` | Meson build directory, for per-object sizes and toolchain identity. | No | |
| `throughput-only` | Re-measure only throughput and merge into an existing output JSON (refreshes a cached baseline on the candidate's runner). | No | `false` |

### Action: `nschimme/faac-benchmark/report`

Consolidates multiple result JSONs into one Markdown report + GitHub Step
Summary, and writes `summary.md` for a PR comment.

| Input | Description | Required | Default |
| :--- | :--- | :---: | :--- |
| `results-path` | Directory containing result JSON files. | Yes | |
| `base-sha` | Baseline commit SHA (else pulled from JSONs). | No | |
| `cand-sha` | Candidate commit SHA (else pulled from JSONs). | No | |
| `summary-only` | Generate only the high-signal summary. | No | `false` |
| `report-output` | Output filename for the full Markdown report. | No | `report.md` |
| `summary-output` | Output filename for the Markdown summary. | No | `summary.md` |
| `cases-output` | Output filename for per-clip test cases details (optional). | No | |
| `strict-decode` | Treat candidate decode validation failures as hard regressions. | No | `false` |
| `gates` | Comma-separated gate names allowed to fail (`mos`, `footprint`, `throughput`, `bd_rate`, `haze`, `decoder`, `gapless`, `onesided`). | No | |
| `footprint-allow` | Accept up to BYTES of code footprint growth without failing. | No | `0` |
| `skip-graphs` | Skip generating Mermaid.js charts in the report. | No | `false` |
| `fail-on-regression` | Fail job if compare_results detects regressions. | No | `true` |

## Consolidating results

```bash
python3 compare_results.py <results_dir_or_files> \
    --output report.md --summary-output summary.md \
    [--base-sha SHA] [--cand-sha SHA] [--strict-decode]
```

`compare_results.py` exits non-zero when it finds a regression or missing data,
which fails the CI job.

It also fails with `HARNESS ERROR:` if a suite's recorded argv disagrees with
its rate-control name, rate-control suites produce the same streams, or AUTO
mode fails to resolve HE-AAC for `48k_stereo_32k` (legacy faac is exempt).

## Decode-error gating (`--strict-decode`)

Each candidate clip carries a `decode_error` field from phase 1's decode
validation. The report always shows a **Decode Errors** count.

* **Default (no flag):** decode errors are reported but do **not** fail the run.
  This warn-first default exists so the long-reliable LC benchmark can't be
  red-walled by a benign ffmpeg stderr quirk before the strict check is proven
  clean on the full corpus.
* **`--strict-decode`:** a candidate that fails decode validation is treated as
  a hard regression (`💀`) and fails the run. Enable this once the strict
  decoder check has been validated as clean across the LC corpus (it has, as of
  this change: 0 decode errors over 448 LC clips spanning all scenarios).

## Choosing gates (`--gates`)

`compare_results.py` records every verdict as a named gate — `mos`,
`footprint`, `throughput`, `bd_rate`, `haze`, `decoder`, `gapless`, `onesided` — and `--gates NAMES` selects which of
them may fail the run. Unselected gates still appear in the report, as skips,
so narrowing the selection never hides an axis.

The `haze` gate (see [Bass Haze](metrics.md#bass-haze); details [below](#the-haze-gate))
guards a defect the corpora and MOS cannot see, so a change to window selection
or block switching cannot bring it back without any other gate moving.

**For rate-control work, gate on `bd_rate` and read `mos` as context:**

```bash
python3 compare_results.py results/ --gates bd_rate,footprint,throughput
```

The `mos` gate compares two builds at the same requested `-b` while letting the
bitrate they actually deliver differ. Those two quantities are not independent:
faac master overshoots its target by ~4.6%, and the overshoot buys quality it
is then credited with. So the default gate systematically rewards spending more
bits and penalises any change that tightens accuracy — which is not a
hypothetical, it is how three separate rate-control efforts were judged before
the effect was identified. `bd_rate` holds quality fixed and measures bitrate
instead, so an accuracy change can be judged on its coding efficiency.

The difference is not cosmetic. Scoring nschimme/faac#454 against master, the
same run reports:

| gate | verdict |
| :--- | :--- |
| `mos` (raw, fixed `-b`) | passes |
| `bd_rate`, segmented by object type | **fails** — +0.816% HE, +0.705% LC |
| `bd_rate`, pooled across the HE→LC switch | warns only — +0.401% |

The third row is why `object_type` is recorded per encode (see
`phase1_encode.py`): without it the ladder cannot be segmented, the fit runs
across AUTO's HE→LC switch between 96k and 128k, and the loss reads as roughly
half of what either segment actually shows.


## The haze gate

Phase 4 (`phase4_haze.py`) builds three deterministic test clips in memory (no
download), encodes them with fixed options, decodes them and measures the decoded
audio. It reads nothing from the stream's syntax, so it measures whatever the
encoder wrote. The gate compares the candidate's measurements with the baseline's
and asserts no absolute level.

**Clips**

- *Bass*: one second of digital silence, then six seconds of a 58 Hz bass with a
  little second and third harmonic and a slow amplitude swell, on the 24-bit grid.
  The 58 Hz period (827 samples) is longer than the encoder's 256-sample
  block-switching window, which the HE core's attack test trips on.
- *Treble control*: the same bass under broadband treble at -50 dB re full scale.
  It has no haze to remove, so it must read about 0 dB.
- *Attack control*: five kicks over digital silence, one a second, each with a
  short click.

**Cases and roles**

| Case | Clip | Encoder settings | Role |
| :--- | :--- | :--- | :--- |
| `lc_q200` | bass | LC, `-q 200` (high-quality VBR) | bass |
| `he_q50` | bass | HE-AAC, `-q 50` | bass |
| `he_b32` | bass | HE-AAC, `-b 32` (total kbps) | bass |
| `ctl_lc_q200` | treble control | LC, `-q 200` | control |
| `ctl_he_q50` | treble control | HE-AAC, `-q 50` | control |
| `atk_he_q50` | attack control | HE-AAC, `-q 50` | attack |

LC and HE only select the encoder options: they are different code paths (window
shape for LC, block switching for HE), which is why both are covered.

**Measured per case**, from the decoded left channel:

- *haze*: the decoded power between 1.2 and 8 kHz minus the source's, in dB, over
  2.5-5.5 s (inside the bass, past the onset). The band stops at 8 kHz because that is
  the waveform-coded core: HE-AAC codes what lies above parametrically (SBR), so its
  level there follows the SBR noise floor and envelope, not the window leakage this
  gate guards.
- *pre-onset error* (attack clip): the error (decoded minus source, below 8 kHz,
  after aligning the codec delay) in the 20 ms before each of the five kicks, in dB.
  The kicks are at known times, so no onset detection is needed, and the cut at
  8 kHz keeps out the SBR band, which is not waveform-matched. Only samples before
  the kick are filtered: a zero-phase low-pass spreads energy backwards, so the
  kick's own coding error must stay out of the window.

The block is stored under `haze` in the results JSON.

**What fails**

- `bass` and `control`: haze up by more than 3 dB against the baseline.
- `attack`: the pre-onset error up by more than 1.3 dB on average over the kicks, or
  by more than 6 dB at any one kick.
- A case the baseline measured but the candidate did not (a crashed encode, a
  missing block) fails. A baseline without the metric (for example a cached result)
  skips.

The attack thresholds come from a known-answer run: an encoder forced to code every
frame long raises the pre-onset error by 2.9 dB on average (worst kick 5.5 dB),
which fails on the mean; a change that lets only bass-heavy frames go long measures
-0.03 dB on average (worst kick +0.4 dB), which passes. This catches an
all-long regression, not a mild one. The share of short windows is not gated: it
moves with block-switching changes that leave the audio no worse.

**Reference values** (an encoder with the defect, then one without it): haze LC
`-q 200` +37.5 dB then +15.6 dB; HE `-q 50` +55.5 dB then +13.7 dB; HE `-b 32`
+54.2 dB then +7.3 dB; both treble controls 0.0 dB, unchanged. The pre-onset error
is -13.9, -8.9, -10.7, -9.3 and -11.3 dB at the five kicks and moves by at most
0.7 dB. These agree on macOS clang and on Linux GCC 13 for amd64 and arm64: the
haze to within 0.3 dB, and the pre-onset error to within 0.6 dB per kick (identical
for the encoder with the defect).

**Limits**: one synthetic passage at one pitch. A bass with many strong harmonics,
or at another pitch, exercises different paths (the HE core already codes a pure
45 or 70 Hz bass long). It is a regression guard, not a perceptual ground truth.
Phase 4 does not depend on the rate-control mode, so each of the three
rate-control jobs per architecture repeats the same measurement; it takes a few
seconds.

## Multi-Encoder Leaderboard (`leaderboard.yml`)

The repository includes an automated workflow to compare `faac` against other
stable AAC encoders (FDK-AAC, FFmpeg internal).

- **Triggers**: On every push or pull request to `master`.
- **Output**: Generates a competitive leaderboard in the **GitHub Action Summary** and as a downloadable `leaderboard_ci.md` artifact.
- **Metrics**: Reports Quality (MOS), Stereo Fidelity, Encoding Speed, and Bitrate Accuracy across all scenarios.

To trigger manually:
Go to **Actions** -> **Multi-Encoder Leaderboard** -> **Run workflow**.

## Provenance

Pass `--faac-git-sha` to `run_benchmark.py` to stamp the
result JSON with build provenance (`faac_git_sha`, `faac_args`), so CI artifacts are self-describing and comparable across runs.

### Decoder output gate

Supply `faad-bin` (candidate) and `faad-ref-bin` (baseline), both defaulting to
empty, to enable Phase 5. The equivalent runner options are `--decoder-bin` and
`--decoder-ref-bin`; `--skip-decoder-diff` disables it.

The scoring decoder defaults to `auto`: the merged FAAD3 at
`$FAAC_SRC/build/frontend/faad` (with `$FAAC_BUILD_DIR` available for a custom
build directory). When `faad-bin` is a FAAD3, auto uses that build's own
decoder. Pass `faad-bin` to both baseline and candidate runs when comparing
builds so both runs use the corresponding FAAD3.

The FAAC benchmark CI builds the pinned FAAD2 2.11.4 and passes it explicitly
as `faad-ref-bin`, with the in-tree FAAD3 passed as `faad-bin`. This enables
Phase 5 output comparisons without changing the default scoring decoder. Other
workflows do not build or select the pinned FAAD2 automatically.

The candidate's `decoder_diff` block compares both binaries on the same Phase 1
matrix streams, capped at 200 with an equal share for every profile. Missing
binaries or a missing candidate block skip the `decoder` gate with a reason. A candidate decode failure
where the baseline succeeds fails, and so does a change of length or format.
Up to 60 streams whose samples differ are scored against the original:

| Changed streams | Gate |
| :--- | :--- |
| MOS or stereo error worse by more than 0.05 | fails |
| Could not be scored | fails |
| No such loss | warns, as "Decoder Output Changed" |

Baseline decode failures are recorded in cases, not counted as candidate
regressions. The decoder-output section reports exact matches, differences, and
decode failures; per-stream details appear only in the cases document.

The FAAC benchmark workflow keeps this cross-version FAAD2-vs-FAAD3 comparison
informational by excluding the `decoder` gate. The per-rate summaries show exact
PCM match counts and the scores of changed streams. The
consolidated report uses `compare_results.py` in summary-only mode to roll up
the ABR and VBR results. It keeps the one-line [`Attacks` row](transients.md#shift-over-all-clips) and omits the other
transient details and the decoder details, which remain in the per-rate reports.

The FAAC repository's CI also uses this report action and posts `summary.md` as
a pull request comment. Its consolidated report invocation should set
`summary-only: true` so the comment stays a rollup. Decoder and transient details
remain available in the per-rate reports uploaded by its benchmark jobs.

`--gates` lists gates permitted to fail the job, exactly as for `haze` and
`footprint`. Include `decoder` to enforce it. To acknowledge an intentional loss,
explicitly select the other gates and omit `decoder`, for example
`--gates mos,footprint,throughput,bd_rate,haze`. The change remains visible.

To check an existing directory independently (start with an empty JSON object):

```sh
printf '{}\n' > results/decoder-smoke.json
python3 phase5_decoder_diff.py results/decoder-smoke.json path/to/streams \
  --all-streams --decoder-ref-bin path/to/base/faad --decoder-bin path/to/cand/faad
```

The `stereo` and `transient` gates only warn. They mark a loss that MOS hardly
sees, so that it is decided on and not missed; they never fail a run.

The comparison summary also includes a flag-only suite-level transient block
when current paired NPER and post-onset residual scores cover at least three
events per clip on both sides. It shows coverage, means, deltas, and the
improved / traded / regressed counts. Pre-echo is the target metric; residual
is a cost. A residual rise of at least 1 dB is traded when NPER improves by at
least 1 dB, and regressed otherwise; an NPER rise of at least 1 dB also
regresses. Up to three worst regressed pairs are listed by max(dNPER, dRes);
traded pairs are never flagged. It changes no gate or MOS ranking. See
[transient diagnostics](transients.md#merge-decision-reports). For a single-job
comparison, pass `--baseline baseline.json` to `render_job_summary.py`, or set
the benchmark action's optional `baseline-json` input to an available baseline.
