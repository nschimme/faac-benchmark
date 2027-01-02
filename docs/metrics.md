# Metric Definitions & Audio Quality Assessment

This document outlines the perceptual, acoustic, and efficiency metrics used to evaluate audio encoders.

## Perceptual Audio Quality (MOS)

Perceptual quality is measured on a **1.0 to 5.0 Mean Opinion Score (MOS)** scale, reflecting objective human listening quality models:
- **Speech Content**: Evaluated using **ViSQOL** (Virtual Speech Quality Objective Listener), optimized for speech intelligibility and telephony bandwidths. ViSQOL corpora are looped/trimmed to 5-10 s clips; Zimtohrli-scored corpora use the full original clips.
- **Music & Full-Band Audio**: Evaluated using **Zimtohrli**, a psychoacoustic model sensitive to temporal smearing, transient preservation, pre-echo, and high-frequency distortion.

### Overall Ranking Floor: 1st Percentile MOS ($P_1$) / 99% Floor MOS
- **1st Percentile MOS ($P_1$)**: The score threshold that **99% of tested audio clips equal or exceed**.
- **Why $P_1$ beats Worst MOS**: Absolute Minimum/Worst MOS is a single-sample metric ($N=1$) vulnerable to anomalous test sample artifacts or single-file flukes. $P_1$ filters out single-file outliers while accurately measuring the encoder's true quality floor on difficult audio.
- **Skipped clips**: A clip that others encoded and an encoder did not counts as 1.0, so leaving out hard scenarios cannot raise its rank.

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

### Stereo image (a second axis, warn-only gate)

The frame coherence above is a broadband, time-domain figure, so the low band dominates it and it cannot say where in the spectrum an image was lost. This axis scores the whole range, band by band. It sits beside MOS and is never added to it: MOS is monaural, so a change that trades timbre for image moves one axis and not the other, and a blended number would hide the trade.

- **Score**: per band (0.2-0.5, 0.5-1, 1-2, 2-3.5, 3.5-5, 5-8, 8-12, 12-16 and 16-20 kHz), the mean over one-second windows of |ICC(source) - ICC(decode)|. Below 2 kHz ICC is the signed real inter-channel coherence the parametric-stereo tool codes (summed cross-spectrum over the geometric mean of the channel energies); the sign is kept, so a narrowed image, a widened one and a polarity error all register. From 2 kHz up it is the per-bin coherence magnitude, energy-weighted across the band. Above about 1.5 kHz listeners follow the envelopes at the two ears, not the fine-structure phase, and a band-summed real ICC scores an inter-channel delay of a few tens of microseconds as a loss of image: on `fatboy` it read 0.77 for a band whose per-bin coherence is 0.98, and it rated intensity stereo, which writes in-phase copies, as improving it. About half the corpus's sources show a gap above 0.1 between the two at 12-16 kHz.
- **Unit**: steps of the ISO parametric-stereo ICC quantiser (`ps_icc_invq`, 0 = fully coherent, 7 = anti-phase). The grid is finest near +1, where listeners resolve coherence best. Raw differences are stored beside it.
- **Source floor**: a window where the source band is more than 40 dB under the window's total is not scored. Only the source decides, so a decode that empties the image of a band still scores the worst case for that window.
- **Bandwidth is not image**: each band's decoded energy relative to the source's is recorded. A band either build delivers below -20 dB, or whose level differs between the two builds by more than 0.5 dB (the 99th percentile of the level change between identical encodes 2 kbps apart is 0.16 dB), is left out of that clip and shown as "not comparable", so a lowpass is not read as image damage, nor a build that carries more or less of a band credited for what it carries. Bandwidth belongs on its own axis.
- **Aggregate**: the equal-weight mean of the gated bands, those up to 16 kHz, that both builds delivered at a matching level for at least half the clips at every rung. The weights are fixed and are not tuned. The 16-20 kHz band is scored and shown in the details as "not gated": it is the noisiest band (its noise floor is five times the others') and the least audible, and encoders' lowpasses sit near it. The summary names the gated band that moved most.
- **Decoders**: each clip is scored on the scoring decoder and on FFmpeg, and the results record which decoder produced each number. A decoder that ignores a stereo tool shows no change, so a change only a spec-following decoder realises is reported as closer on that decoder and unchanged on FFmpeg. A requested decoder that fails is recorded as `<decoder>->ffmpeg` (or `->faad2`) and is not used as that decoder's score.
- **Ladders**: results are compared across the same ladders `bd_rate` fits, one corpus at one object type. Each build's rungs are placed at the bitrate they actually delivered and joined by a monotone curve; the band figure is the difference between the two curves (positive = candidate closer to the source) integrated over the log bitrate they share. Spending more bits therefore earns no credit, which matters for VBR. HE ladders are reported in the details and never gated: above the SBR crossover a band measures the decoder's SBR stereo, not noise substitution.
- **Report**: the summary shows one `Stereo image` row, and only when the aggregate moves by more than the noise floor or a trade needs a decision. The `stereo` gate is a decision gate and is quiet unless it fires. It warns when the image is farther from the source than the floor, and says "a trade, needs a decision" when the image and `bd_rate` move in opposite directions, either way; it does not fail a run. There is no hard-fail line because none exists for this metric: FAAC's whole gap to Apple, integrated over the LC ladder, is 0.0055, under twice the floor, and reverting an accepted masking change (a normal quantizer PR) moves the aggregate by 0.005, so any line above the floor would block ordinary work and catch nothing a real regression produces. Every band and rung is in the collapsed details.
- **Noise floor**: 0.003 steps on the aggregate. On CI's own full dataset, two bitstream-changing changes that are not stereo changes moved it by at most 0.0002 (aiming ABR 1% high, bitrate +0.86%) and 0.0005 (reverting a past CBR rate-control commit), on both decoders and both LC ladders; the floor is twice the larger, rounded up, with a minimum of 0.003. A single band is much noisier (the 12-16 kHz band's 95th percentile is 0.03 on 19-clip subsets), so the gate reads the aggregate. VBR was not exercised by those two changes, so its floor is not known.
- **Checked against**: synthetic degradations of corpus clips applied inside one band at a time. Independent noise (a PNS-like loss) is monotone on every clip in all nine bands, identical noise in both channels (a control that must not register) reads under 0.01 of the independent-noise effect, and delay and gain invariance hold; a delay of the right channel registers strongly below 1.5 kHz (1.5-4 steps) and not from 2 kHz up (0.001 at 0.1 ms, 0.008 at 0.3 ms). Real encodes behave as they should: `--no-pns` moves only the bands above 12 kHz (+0.5 and +1.4 steps; at most 0.004 below 3.5 kHz), a mark that only a spec-following decoder honours changes FAAD3's score and leaves FFmpeg's exactly identical in every band, forced intensity stereo at 96 kbps registers from 0.5 kHz up on both decoders, a lowpass at 12 kHz moves the aggregate by 0.01 (under the floor), and the short-window mid/side probe is farther from the source on `fatboy` at 12-16 kHz (-0.36), as it is across the corpus.
- **Limits**:
  - It has not been validated against listeners. Its magnitude-squared predecessor rank-correlated with IgorC's 128 kbps AAC-LC grades at +0.70 [0.43, 0.86], against +0.77 for benchmark MOS, was confounded with the encoder family, and ranked Apple and FDK better than FFmpeg's new encoder on `fatboy`, where the listener rates them worse; the present metric has not been re-scored against that set.
  - Neither form sees level balance, so a width ladder is not monotone on a panned source, and an intensity-stereo or mid/side error that shifts the balance without changing the correlation is invisible. Above 2 kHz a side channel that outweighs the mid channel also folds. Per-band level difference is the next component.
  - Above 2 kHz it cannot see the loss of interaural envelope timing on transients, by design: that needs an envelope measure, not a per-bin one.
  - A delay of 1 ms or more still reads a little at 2 kHz and above (0.04-0.18 steps, about the same in every band) because it is a few percent of a 21 ms analysis segment and the unit is steep near full coherence.
  - The per-bin coherence of two independent signals reads about 0.1, not 0, with this segment length, in both the source and the decode.
  - The 200-500 Hz band leaks into 0.5-1 kHz, about 0.2 of its own effect.
  - Intensity stereo changes the score in every band, and in the 0.5-3.5 kHz bands it makes it worse at 96 kbps, so a stereo-tool policy change needs the whole aggregate, not one band.


---

## Transient Fidelity & Attack Preservation

Percussive attacks can expose two distinct errors: energy may arrive too early before an onset (pre-echo), or the attack may be smeared and arrive late. The scoring pipeline retains these as diagnostics separate from MOS and stereo image fidelity. The leaderboard shows pre-echo in a collapsed diagnostic section; the A/B comparison report shows [a shift over all clips](transients.md#shift-over-all-clips) in one row and single clips in the per-rate reports.

### Attack-centroid shift

`attack_centroid_ms` measures the difference in energy-weighted temporal centroid after a detected onset, decoded versus reference. Positive values mean decoded energy arrives later; negative values mean it arrives earlier. Values closer to zero indicate better timing fidelity. This is a diagnostic timing measure, not a perceptual score.

### Reference-locked pre-echo

`pre_echo_db` measures high-pass (2 kHz) energy in the 6-to-1 ms interval before a refined onset selected from the reference. The 0-to-12 ms post-onset interval supplies event context. Events are eligible only when reference pre-onset energy is at least 20 dB below post-onset energy. The energy floor is -80 dB relative to that event's reference post-window power. A bounded global alignment lag (±250 ms at 48 kHz) is estimated per recording; measurements are retained per channel.

Raw per-event values are signed: positive values indicate excess decoded pre-onset energy; negative values can reflect attenuation. The leaderboard clamps each event to `max(0, dB)` before pooling, so attenuation cannot cancel excess elsewhere. It shows only the mean positive excess per scenario, inside a collapsed details section; the value does not affect ranking and is not a merge gate. Raw per-clip values remain available in result data and the dedicated TNS evaluation output.

Quiet-reference eligibility limits coverage. Dense material can have no eligible events; a valid empty score list is no value, not zero. In the leaderboard, – also covers rows without a current scored metric, such as failed, missing, or legacy measurements; consult result status and error details to distinguish those cases. Attenuation or high-frequency removal can also lower pre-echo energy without improving fidelity. Treat pre-echo and attack measurements as diagnostics rather than audibility or overall-quality scores. See [Diagnostic scripts](scripts.md) for fresh-run and backfill commands.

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
BD-rate models rate-quality curves across bitrates using each curve's running maximum of MOS with segment-by-segment piecewise-linear integration. Least-squares cubics swing between unevenly spaced rungs near MOS saturation, and PCHIP's non-local knot slopes bow an unchanged lower interval upward when only an upper rung improves — both can score a dominating candidate as a loss, while piecewise-linear cannot. Keeping every rung on the running-maximum curve charges a rung that drops to or below a cheaper rung's MOS as bits spent for no gain, and preserves dominance in both directions even under MOS noise. Integration is bounded by the shared MOS overlap (gains above the baseline's top rung are not credited, and a loss at the candidate's top rung can be missed when it falls below a cheaper rung, so read it alongside the MOS gate). Older PCHIP BD-rate figures are not directly comparable to piecewise-linear ones; re-score both sides when comparing. Curves are segmented by codec profile (e.g., Low Complexity LC vs. High Efficiency HE-AAC) to ensure fair comparisons within identical coding profiles.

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

- **Flash / Code Footprint (ROM)**: Calculated as `.text + .rodata + .data`, summed over all four shared libraries of the faac build (`libfaac`, `libfaad`, `libfaam`, `libfaar`; per-library breakdown recorded in `lib_footprint_breakdown`). Includes executable instructions (`.text`), read-only constants/tables (`.rodata`), and initial values for writable variables (`.data` stored in Flash before startup).
- **Static Process RAM Footprint**: Calculated as `.data + .bss`. Initialized and uninitialized writable variables allocated in RAM when loaded into process memory. Converting mutable tables to `const` reduces `.data`, directly saving RAM.
- **Peak Dynamic RAM (Max RSS)**: Measured in isolated single-process runs during throughput benchmark passes to track peak physical memory high-water marks (in KB/MB) free from parallel worker pool overhead.

## Gapless Playback

An MP4 records the encoder delay and padding in an edit list (`elst`) and an
`iTunSMPB` tag. Without them a player cannot trim the priming samples. The gapless check
(`gapless.py`, run alongside Phase 2) reads, for up to 100 streams per run, whether either tag is
present, then decodes the stream with the merged FAAD3 (which trims by them) and
reports `frame_error` (decoded minus source frames, at the source rate) and `lag`
(sample offset against the source, searched within the codec-delay window). The `lag` of a
stream is report-only: at low rates the decode keeps only some partials and the music's own
periodicity makes several lags look equally good, so it can read hundreds of samples off a
stream that is aligned.

The delay itself is measured on a synthetic probe, once for every distinct configuration (scenario
and encoder flags) in the whole matrix, not only the sampled streams. The probe is 12 s of seeded
log-sweep bursts, a different sequence per channel, encoded with the configuration's own flags,
decoded with FAAD3 and compared per channel in the 300 Hz to 6 kHz band by correlation peak
magnitude (polarity is kept). A configuration's delay is the median over its channels, since a
delay moves every channel alike while the low-rate core's phase error does not (a 12 kbps stereo
decode reads about -11 and +12). Each probe also carries a self-test: a 1337-sample shift injected
into its decode must be read back within 8 samples, and the probe must be coded as the same
object type (LC or HE) as the stream it stands for. A probe that fails either, or cannot be
encoded, fails the gate; it is never skipped. Results written before the probe carry no
`configs` and are judged on the stream's own lag as before.

The `gapless` gate judges each stream by what it claims, so builds that predate
the tags are not failed for lacking them:

- a candidate stream **with** tags must be sample-exact: |`frame_error`| <= 4 and its
  configuration's probe delay |`lag`| <= 8 samples, otherwise it fails;
- a stream that **had** tags in the baseline and has none in the candidate fails;
- a stream untagged on both sides is not judged, and a run with no tagged stream
  on either side is reported as a skip, never a pass.

Old faac decodes by accident of its muxer (1.30: aligned, 1.40: 2048 samples
late), which is why untagged streams are never required to be exact. The block is
stored under `gapless` in the results JSON.

## One-sided sounds

Does a loud channel survive next to a quiet one? The corpora have sound on both sides,
so MOS cannot see a joint-stereo fault that only a one-sided recording shows. FAAC 3.2
lost the right channel of such files in xHE-AAC with every gate green.

`onesided.py` encodes 18 synthetic three-second sounds (a tone, a high tone or a chord,
next to silence, dither or a quiet tone, on either side) as AAC-LC, HE-AAC and xHE-AAC,
and decodes them with FAAD. A file is wrong when the loud channel drops by more than
6 dB in any 50 ms, the decode is short, or the decoder fails. No MOS, so it takes seconds.

The `onesided` gate fails a file that the baseline got right, and warns about one that
was already wrong. To try an encoder in every installed decoder:

```sh
python3 onesided.py --encoder-bin path/to/faac --faad-bin path/to/faad --all-decoders
```

FFmpeg is shown but never counted: 9.1 fails on one-sided xHE-AAC files from several encoders.

## Decoder output equality

Phase 5 (`phase5_decoder_diff.py`) decodes each selected `.m4a` stream once with
baseline faad and once with candidate faad into fresh temporary WAV paths. It
compares signed 16-bit PCM samples exactly, excluding WAV headers. It performs no
alignment, truncation or tolerance. Up to 60 streams that differ are then scored
against the original, with `mos_*` and `stereo_error_*` for each decoder.
Frame counts are samples per channel; `first_diff_sample` is a zero-based
interleaved sample index (the common-prefix length for a pure length change).
`max_abs_diff` is in PCM integer units, and `snr_db_vs_base` uses the baseline
energy and zero-pads unequal lengths for diagnostics only. Undefined SNR is null.
Channel-count or sample-rate changes also count as changed output.

The JSON `decoder_diff` block counts `streams` and `unchanged`, retaining details
only in `changed` and `failed`; missing binaries produce `{"skipped": "reason"}`.
The `decoder` gate warns about a difference and fails on a loss; see
[Decoder output gate](ci.md#decoder-output-gate).
