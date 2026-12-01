# Metric Definitions & Audio Quality Assessment

This document outlines the perceptual, acoustic, and efficiency metrics used to evaluate audio encoders.

## Perceptual Audio Quality (MOS)

Perceptual quality is measured on a **1.0 to 5.0 Mean Opinion Score (MOS)** scale, reflecting objective human listening quality models:
- **Speech Content**: Evaluated using **ViSQOL** (Virtual Speech Quality Objective Listener), optimized for speech intelligibility and telephony bandwidths. ViSQOL corpora are looped/trimmed to 5-10 s clips; Zimtohrli-scored corpora use the full original clips.
- **Music & Full-Band Audio**: Evaluated using **Zimtohrli**, a psychoacoustic model sensitive to temporal smearing, transient preservation, pre-echo, and high-frequency distortion.

### Overall Ranking Floor: 1st Percentile MOS ($P_1$) / 99% Floor MOS
- **1st Percentile MOS ($P_1$)**: The score threshold that **99% of tested audio clips equal or exceed**.
- **Why $P_1$ beats Worst MOS**: Absolute Minimum/Worst MOS is a single-sample metric ($N=1$) vulnerable to anomalous test sample artifacts or single-file flukes. $P_1$ filters out single-file outliers while accurately measuring the encoder's true quality floor on difficult audio.

### Interpretation Guide
- **Scale**: 1.0 (Bad) to 5.0 (Imperceptible / Transparent).
- **Score Delta ($\Delta \text{MOS}$)**: $\text{Candidate Score} - \text{Baseline Score}$. Positive values indicate quality gains.
- **Perceptual Significance**:
  - $|\Delta| \le 0.01$: Inaudible / measurement noise.
  - $|\Delta| \ge 0.05$: Noticeable quality shift in listening tests.

---

## Stereo Image Fidelity

Stereo fidelity measures how accurately an encoder preserves the spatial soundstage, inter-channel phase, and inter-aural coherence of stereo recordings.

- **Metric**: $1.0 - \text{Inter-Channel Coherence Error}$.
- **Scale**: $1.0$ represents perfect spatial imaging relative to the uncompressed reference.
- **Interpretation**: Higher values indicate truer stereo imaging. A positive delta ($\Delta > 0$) means the candidate encoder preserved stereo separation and spatial depth better than the baseline.

### High-frequency left/right coherence (report only)

The frame coherence above is a broadband, time-domain figure, so the low band dominates it. Noise substitution acts above 12 kHz, where a decoder fills each channel of a pair with its own noise and a nearly mono band loses its image. The summary therefore also reports, per band (5-8, 8-12 and 12-16 kHz), the mean over one-second windows of the difference between the reference's and the decode's magnitude-squared left/right coherence. It is a report-only line, not a gate.

- **Delta**: the reduction in that error against the baseline; positive means the candidate is closer to the source.
- **Decoder**: the line names the decoder that scored each side, as `base X / candidate Y` when they differ. A decoder that ignores a stereo tool shows no change. A requested decoder that fails is scored through FFmpeg, or FAAD2 if FFmpeg cannot decode the file, and recorded as `<decoder>->ffmpeg` or `<decoder>->faad2`, so check the name before reading the number.
- **Silence**: a window where the reference's coherence is undefined (a silent channel) is left out. A decode that is undefined where the reference is not scores the largest error possible there.
- **Blind spots**: magnitude-squared coherence ignores polarity and level, so a flipped or attenuated channel scores no error; a wrong intensity-stereo sign does not show here. A band above the encode's lowpass scores whatever the decode leaves there, so a bandwidth change can read as a coherence change.
- **Limits**: in IgorC's 128 kbps AAC-LC listening test (12 clips, five encoders) the mean of the three bands rank-correlated with the listener's grades at +0.70 [0.43, 0.86] (pooled within-clip Spearman, clip-bootstrap 95% interval), against +0.77 for benchmark MOS. Without FFmpeg's twoloop encoder it was +0.54 against +0.63. Among Apple and FDK alone it was +0.37 [-0.15, +0.75] against +0.11 [-0.26, +0.44]; neither interval excludes zero. It is confounded with the encoder family, and on `fatboy` it ranked Apple and FDK better than FFmpeg's new encoder, where the listener rates them worse. It is a diagnostic, not a quality score.

---

## Transient Fidelity & Attack Preservation

Percussive attacks can expose two distinct errors: energy may arrive too early before an onset (pre-echo), or the attack may be smeared and arrive late. The scoring pipeline retains these as diagnostics separate from MOS and stereo image fidelity. The leaderboard shows pre-echo in a collapsed diagnostic section; the standard A/B comparison report does not show transient values.

### Attack-centroid shift

`attack_centroid_ms` measures the difference in energy-weighted temporal centroid after a detected onset, decoded versus reference. Positive values mean decoded energy arrives later; negative values mean it arrives earlier. Values closer to zero indicate better timing fidelity. This is a diagnostic timing measure, not a perceptual score.

### Reference-locked pre-echo

`pre_echo_db` measures high-pass (2 kHz) energy in the 6-to-1 ms interval before a refined onset selected from the reference. The 0-to-12 ms post-onset interval supplies event context. Events are eligible only when reference pre-onset energy is at least 20 dB below post-onset energy. The energy floor is -80 dB relative to that event's reference post-window power. A bounded global alignment lag (±250 ms at 48 kHz) is estimated per recording; measurements are retained per channel.

Raw per-event values are signed: positive values indicate excess decoded pre-onset energy; negative values can reflect attenuation. The leaderboard clamps each event to `max(0, dB)` before pooling, so attenuation cannot cancel excess elsewhere. It shows only the mean positive excess per scenario, inside a collapsed details section; the value does not affect ranking and is not a merge gate. Raw per-clip values remain available in result data and the dedicated TNS evaluation output.

Quiet-reference eligibility limits coverage. Dense material can have no eligible events; a valid empty score list is N/A, not zero. In the leaderboard, N/A also covers rows without a current scored metric, such as failed, missing, or legacy measurements; consult result status and error details to distinguish those cases. Attenuation or high-frequency removal can also lower pre-echo energy without improving fidelity. Treat pre-echo and attack measurements as diagnostics rather than audibility or overall-quality scores. See [Diagnostic scripts](scripts.md) for fresh-run and backfill commands.

---

## Bass Haze

A loud, steady bass that plays on its own (nothing else above about 1 kHz comes close to its level) can leave a faint broadband hiss in the encoded file, because the transform windows spread the bass energy across the whole spectrum and the encoder then quantizes that spread badly. It is audible on clean recordings and invisible to the music corpora, which never contain such a passage. It also barely moves MOS: the same defect costs about 0.9 MOS when the content above 1 kHz is scored alone and about 0.1 when it is scored together with the bass. So this metric measures it directly.

- **Measurement**: a short synthetic test clip, a deep bass tone over digital silence, is encoded with fixed settings (LC and HE-AAC), decoded, and the decoded audio is compared with the source, with no perceptual model involved. It records how much extra energy the decoded audio carries between 1.2 and 8 kHz, the part of the spectrum the codec reproduces waveform by waveform (the haze). HE-AAC codes the band above it parametrically, so its level there reflects other settings, not this defect.
- **Scale**: haze is in dB above the source; 0 dB means none. The number is only meaningful against the baseline, not as an absolute level: on the bass clip an encoder with the defect sits roughly 37-55 dB above the source and one without it roughly 7-16 dB, while the control clips read 0 dB.
- **Interpretation**: lower is better. A negative delta against the baseline means the candidate removes haze; a positive one means it has come back. Two more clips keep the result honest: the same bass under quiet treble, where there is no haze to remove and the reading must stay near 0 dB, and a series of kick drums, where the error just before each kick must not grow, so that removing the haze does not smear real attacks.
- **Reporting**: unlike the metrics above, it is not an average over the corpus. It is a pass/fail regression guard, reported as the `haze` gate in the summary, so a change to window selection or block switching cannot bring the haze back unnoticed. It does not replace MOS or a listening test, and the clips and thresholds are described under [CI](ci.md#the-haze-gate).

---

## Bjontegaard-Delta Bitrate (BD-rate)

Evaluating quality at a fixed target bitrate can be misleading because encoders often slightly overshoot or undershoot their target. A codec that overshoots spends extra bits to gain quality, appearing "better" than it actually is.

**BD-rate solves this by measuring the percentage difference in bitrate required to achieve the exact same perceptual quality (MOS).**

### How to Read BD-rate
- **Negative BD-rate (%)**: **Superior efficiency.** The candidate encoder achieves identical sound quality using fewer bits (e.g., $-5.0\%$ BD-rate means 5% bit savings).
- **Positive BD-rate (%)**: **Inferior efficiency.** The candidate encoder requires more bits to reach equal quality.

### Curve Fitting & Profile Segmentation
BD-rate models rate-quality curves across bitrates with monotone piecewise-cubic (PCHIP) interpolation through every rung. A least-squares cubic swings between unevenly spaced rungs near MOS saturation and can score a candidate that uses fewer bits for higher MOS at every rung as a loss; PCHIP cannot. Curves are segmented by codec profile (e.g., Low Complexity LC vs. High Efficiency HE-AAC) to ensure fair comparisons within identical coding profiles.

---

## Rate Control & Elementary Stream Bitrate Accuracy

To measure true codec bit distribution without container noise, bitrates are calculated directly from the **audio elementary stream (ES) payload**:

### Why Container Overhead is Excluded
Container headers (such as MP4/M4A `ftyp`, `moov`, and metadata atoms) add 1.5–2.0 KB of fixed non-audio byte overhead. On short audio clips (5–10 seconds at 16–32 kbps), container overhead introduces a false +7% to +15% bitrate "overshoot" that the encoder's rate-control engine is not responsible for.

### Calculation
$$\text{Actual Bitrate (kbps)} = \frac{\text{Elementary Stream Audio Bytes} \times 8}{\text{Uncompressed Audio Duration (seconds)} \times 1000}$$

### Rate Control Modes
- **Average Bitrate (ABR)**: Evaluates how accurately the encoder hits target bitrates and flags systematic overshoot or undershoot bias.
- **Variable Bitrate (VBR)**: Evaluates relative bitrate changes at equal quality settings ($q$), flagging clips where bitrate drifts significantly ($\ge 15\%$) relative to baseline.

---

## Encoding Throughput & Speed

- **Speed (xRealtime / xRT)**: Ratio of encoded audio duration to processing time (e.g., $50\text{xRT}$ means 1 second of compute time encodes 50 seconds of audio).
- **Deterministic Instruction Counting**: Evaluates CPU instruction counts (`I refs`) on fixed benchmark stimuli to eliminate background runner load and host VM timing noise.

---

## Decoder Conformance SNR & MOS Inheritance

Decoder correctness is measured against the **cached ffmpeg decode of the
same bitstream** (the encoder phase's own conformance reference), not the
original uncompressed source -- this isolates decoder-implementation bugs
from the encoder's lossy-compression error, which `snr_db` (measured against
the original) still captures separately.

- **Conformance SNR (`conformance_snr_db`)**: SNR in dB between a decoder's
  output and the ffmpeg decode of the same bitstream. `inf`/bit-exact is
  ideal; the `--gate` FAAD3 check requires >= 60 dB.
- **MOS inheritance**: at conformance SNR >= 60 dB, a decoder's output is
  perceptually indistinguishable from the ffmpeg decode already scored in
  the encoder phase, so it inherits that MOS (`mos_source: "inherited"`)
  instead of a fresh scoring pass. Below 60 dB, or when no reference decode
  is available, the decoder's own output is scored directly
  (`mos_source: "scored"`).

## Robustness: Pass / Fail / Timeout / Runaway

Corrupted-bitstream decoding (a separate decode-only pass, not scored) is
classified per decoder:
- **Pass**: exits cleanly, output PCM size is consistent with the intact
  stream.
- **Fail**: nonzero exit / decode error.
- **Timeout**: exceeded the decode time budget.
- **Runaway**: exits 0 but its output PCM exceeds 4x the intact stream's
  expected size -- it did not fail cleanly, it kept synthesizing audio past
  a desynced frame/length field. Counted as a failure, not a pass.

## Per-Band Spectral Distortion

A diagnostic metric analyzing RMS log-spectral error across 5 frequency bands (0–4 kHz, 4–8 kHz, 8–12 kHz, 12–18.4 kHz, 18.4–24 kHz). This pinpoints precisely where in the frequency spectrum high-frequency roll-off, spectral hole filling, or Bandwidth Extension (SBR) distortion occurs.

---

## Code & Memory Footprint (Flash & RAM)

Evaluating library memory requirements separates non-volatile code storage (Flash/ROM) from active process memory (SRAM):

- **Flash / Code Footprint (ROM)**: Calculated as `.text + .rodata + .data`. Includes executable instructions (`.text`), read-only constants/tables (`.rodata`), and initial values for writable variables (`.data` stored in Flash before startup).
- **Static Process RAM Footprint**: Calculated as `.data + .bss`. Initialized and uninitialized writable variables allocated in RAM when loaded into process memory. Converting mutable tables to `const` reduces `.data`, directly saving RAM.
- **Peak Dynamic RAM (Max RSS)**: Measured in isolated single-process runs during throughput benchmark passes to track peak physical memory high-water marks (in KB/MB) free from parallel worker pool overhead.

## Gapless Playback

An MP4 records the encoder delay and padding in an edit list (`elst`) and an
`iTunSMPB` tag. Without them a player cannot trim the priming samples. The gapless check
(`gapless.py`, run alongside Phase 2) reads, for up to 100 streams per run, whether either tag is
present, then decodes the stream with the merged FAAD3 (which trims by them) and
reports `frame_error` (decoded minus source frames, at the source rate) and `lag`
(sample offset against the source, searched within the codec-delay window).

The `gapless` gate judges each stream by what it claims, so builds that predate
the tags are not failed for lacking them:

- a candidate stream **with** tags must be sample-exact: |`frame_error`| <= 4 and
  |`lag`| <= 8 samples, otherwise it fails;
- a stream that **had** tags in the baseline and has none in the candidate fails;
- a stream untagged on both sides is not judged, and a run with no tagged stream
  on either side is reported as a skip, never a pass.

Old faac decodes by accident of its muxer (1.30: aligned, 1.40: 2048 samples
late), which is why untagged streams are never required to be exact. The block is
stored under `gapless` in the results JSON.

## Decoder output equality

Phase 5 (`phase5_decoder_diff.py`) decodes each selected `.m4a` stream once with
baseline faad and once with candidate faad into fresh temporary WAV paths. It
compares signed 16-bit PCM samples exactly, excluding WAV headers. It performs no
alignment, truncation, tolerance, MOS scoring, or comparison against reference
audio.
Frame counts are samples per channel; `first_diff_sample` is a zero-based
interleaved sample index (the common-prefix length for a pure length change).
`max_abs_diff` is in PCM integer units, and `snr_db_vs_base` uses the baseline
energy and zero-pads unequal lengths for diagnostics only. Undefined SNR is null.
Channel-count or sample-rate changes also count as changed output.

The JSON `decoder_diff` block counts `streams` and `unchanged`, retaining details
only in `changed` and `failed`; missing binaries produce `{"skipped": "reason"}`.
This is an exact-equality check, not a quality score: a difference says neither
decoder is better or worse. The `decoder` gate answers exact equality, with no
thresholds, and should only be enabled when equality is the intended criterion.
