"""
 * FAAC Benchmark Suite
 * Copyright (C) 2026 Nils Schimmelmann
 *
 * This library is free software; you can redistribute it and/or
 * modify it under the terms of the GNU Lesser General Public
 * License as published by the Free Software Foundation; either
 * version 2.1 of the License, or (at your option) any later version.
 *
 * This library is distributed in the hope that it will be useful,
 * but WITHOUT ANY WARRANTY; without even the implied warranty of
 * MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
 * GNU General Public License for more details.

 * You should have received a copy of the GNU General Public License
 * along with this program.  If not, write to the Free Software
 * Foundation, Inc., 59 Temple Place, Suite 330, Boston, MA  02111-1307  USA
"""

# ---------------------------------------------------------------------------
# Corpora
# ---------------------------------------------------------------------------
# A corpus is one directory of reference WAVs in ONE fixed format. It is the
# only place a sample rate or channel count is declared; scenarios point at a
# corpus and inherit both. Before this existed, "mode" meant three things at
# once (which directory, how many channels, which metric engine), which is why
# the suite could only ever describe 16k mono speech and 48k stereo music.
#
# "source" says which downloaded dataset setup_datasets.py builds the corpus
# from; "family" groups corpora that share a rate/channel format so reports can
# chart them together (a MOS-vs-bitrate line is only meaningful within one
# family). "max_clips"/"strata" cap a corpus deterministically -- see
# utils.select_corpus_clips.
# Clips a capped music corpus always keeps: the 25 with at least three
# scored onsets (the only ones the pre-echo metrics can measure), six that
# lose to both Apple and FDK at low rates, and 07_i_want_to_break_free, the
# IgorC 2011 clip the modern encoders disagree on most at 64 kbps. The cap
# fills the rest by stride.
MUSIC_KEEP = [
    "01 castanets.wav", "03 eig.wav", "04 Bachpsichord.wav", "06 trumpet.wav",
    "07 applaud.wav", "08 velvet.wav", "10 Angels_Fall_First_ringing.wav",
    "11 You look good to me.wav", "11ff_.wav", "13 fatboy_30sec.wav",
    "17qu_.wav", "18vr_.wav", "19am_.wav", "23ht_.wav", "24td_.wav", "25rb_.wav",
    "26fr_.wav", "27-last-song-drums-and-trampets.441.16b48k.wav",
    "35_SQAM_glockenspiel_cut.16b48k.wav",
    "Can't Wait Until Tonight (Dry Wurlitzer Mix).16b48k.wav",
    "Changes.16b48k.wav", "ExitMusic.16b48k.wav",
    "Last_Of_The_Mohicanz__Sample_.16b48k.wav", "Robots_old.16b48k.wav",
    "Shinsho_pool_3min45_4min4.16b48k.wav", "SinceAlways.16b48k.wav",
    "07_i_want_to_break_free.wav",
    "clapton_44k.16b48k.wav", "girl.16b48k.wav", "glk.wav", "mof.wav",
    "take_your_finger_frin_my_head.16b48k.wav",
]

CORPORA = {
    "speech_clean_16k": {
        "dir": "speech_clean_16k",
        "rate": 16000,
        "channels": 1,
        "source": "tcd_ref",
        "family": "16k_mono",
        "label": "16 kHz Mono Speech",
        "max_clips": 40,
        # The clean refs mirror the degraded set's naming (R_01_CLIP_FA.wav),
        # one distinct recording per condition, so they stratify the same way:
        # (condition, talker).
        "strata": r"_([A-Z]+)_([A-Z]{2})\.wav$"},
    "speech_clean_24k": {
        "dir": "speech_clean_24k",
        "rate": 24000,
        "channels": 1,
        "source": "tcd_ref",
        "family": "24k_mono",
        "label": "24 kHz Mono Speech",
        "max_clips": 40,
        # The clean refs mirror the degraded set's naming (R_01_CLIP_FA.wav),
        # one distinct recording per condition, so they stratify the same way:
        # (condition, talker).
        "strata": r"_([A-Z]+)_([A-Z]{2})\.wav$"},
    # The degraded TCD-VoIP test set. Kept as a single spot-check scenario, not
    # as the speech quality ladder: ViSQOL scores the encode against the
    # degraded file, so the chop/clip/echo/noise sits in the *reference* and
    # widens the variance a real regression has to clear before it is visible.
    # What it still buys is a genuinely different workload for the quantizer,
    # PNS and block-switch decisions, plus VoIP-transcoding realism.
    "speech_voip_16k": {
        "dir": "speech",
        "rate": 16000,
        "channels": 1,
        "source": "tcd_test",
        "family": "16k_mono",
        "label": "16 kHz Mono Speech (VoIP-degraded)",
        "max_clips": 48,
        "strata": r"_([A-Z]+)_([A-Z]{2})\.wav$"},
    "audio_48k": {
        "dir": "audio",
        "rate": 48000,
        "channels": 2,
        "source": "music",
        "family": "48k_stereo",
        "label": "48 kHz Stereo"},
    # 44.1 kHz exercises a different sample-rate index and a different
    # scalefactor-band table than 48 kHz -- the most common real-world config,
    # and until now completely untested. Resampled once from the same originals
    # as the 48 kHz corpus (not from it), so a native 44.1 kHz clip is never
    # pushed through 48 kHz and back. Honest here because the derived file is
    # itself the reference for scoring.
    "audio_44k1": {
        "dir": "audio_44k1",
        "rate": 44100,
        "channels": 2,
        "source": "music",
        "family": "44k1_stereo",
        "label": "44.1 kHz Stereo",
        "max_clips": 48,
        "keep": MUSIC_KEEP},
    # 32 kHz is the SBR/HE-AAC eligibility boundary (see use_he_aac in
    # compare_codecs.py) as well as a real broadcast rate.
    "audio_32k": {
        "dir": "audio_32k",
        "rate": 32000,
        "channels": 2,
        "source": "music",
        "family": "32k_stereo",
        "label": "32 kHz Stereo",
        "max_clips": 48,
        "keep": MUSIC_KEEP},
    # Mono music. xHE-AAC switches to its speech mode by the content, and only
    # music shows when it does so wrongly.
    "audio_24k_mono": {
        "dir": "audio_24k_mono",
        "rate": 24000,
        "channels": 1,
        "source": "music",
        "family": "24k_mono_music",
        "label": "24 kHz Mono Music",
        "max_clips": 48,
        "keep": MUSIC_KEEP},
    "audio_51": {
        "dir": "audio_51",
        "rate": 44100,
        "channels": 6,
        "source": "ffmpeg",
        "family": "44k1_51",
        "label": "44.1 kHz 5.1 Surround"},
}

# Report ordering for families: mono speech first (ascending rate), then
# stereo (ascending rate), then 5.1 surround. Also drives the sort key in utils.
FAMILY_ORDER = ["16k_mono", "24k_mono", "24k_mono_music", "32k_stereo", "44k1_stereo", "48k_stereo", "44k1_51",
                "16k_mono_xhe", "24k_mono_xhe", "24k_mono_music_xhe", "44k1_stereo_xhe"]

# vbr_q: FAAC's -q (quantizer quality, 1..5000) chosen so its VBR
# output lands near this scenario's "bitrate" for representative content --
# NOT a linear guess. The old table (q = bitrate * 1.25-ish) was never
# checked against real faac output: it undershot by 18-67%, worse at higher
# bitrates, because faac's -q-to-bitrate curve isn't linear. These values
# were found by grid search against GATE_CLIPS content (see
# scripts/calibrate_vbr_q.py) and validated to land within ~1-16% of "bitrate" on
# held-out clips not used in the search. See the note below on when re-running
# scripts/calibrate_vbr_q.py is and is not appropriate -- "after any libfaac
# change that could shift the quantizer curve", which this comment used to
# say, defeats the VBR report's purpose.
#
# One scenario (48k_stereo_48k) is UNAVOIDABLY off target:
# for 48kHz stereo, libfaac's AUTO object-type resolution in VBR mode picks
# HE-AAC when quantqual <= 75 and forces plain LC-AAC above that (see
# HE_VBR_QUANTQUAL_MAX in libfaac/frame.c). On this content HE-AAC tops out
# around ~41 kbps at q=75, and LC-AAC's cheapest encode is ~71 kbps at q=76 --
# there is no -q value that lands in the 42-70 kbps gap between them. It
# sits at the closer edge of the gap and will show a real, expected,
# non-regression bitrate-accuracy deficit (~-15% to -35%) in every report;
# watch the baseline-vs-candidate DELTA for it, not the absolute deviation
# from "bitrate".
#
# REFERENCE BUILD for every bitrate figure quoted in this file:
#   faac master @ 8aebaa31 ("faac-2.1", meson default build)
# Bitrate reachability is a property of the encoder as much as of the format,
# so a number is only interpretable next to the build that produced it. Quote
# the build whenever you record a new one.
#
# vbr_q is deliberately NOT refreshed against whatever the tree does today. In
# VBR mode the regression signal IS the bitrate delta at a fixed -q: base and
# candidate encode at the same vbr_q, so a shift in libfaac's quantizer curve
# shows up in the report. Re-running calibrate_vbr_q.py after such a change is
# the one action that erases the finding. Treat vbr_q like "bitrate" -- a
# constant of the scenario, pinned to the reference build above. Recalibrating
# is a deliberate rebaseline (same class of change as moving "thresh"),
# warranted only once VBR has drifted so far that the run no longer measures
# the intended operating point, and never in the same run as a comparison.
#
# thresh/vbr_q marked PROVISIONAL below belong to scenarios added with the
# corpus rework and have not been through calibrate_vbr_q.py / a baseline run
# yet. Run scripts/validate_scenarios.py (bitrate reachability), then
# scripts/calibrate_vbr_q.py (vbr_q), then one baseline run (thresh) and
# replace them.
#
# A scenario declares mode (which metric engine), corpus (which content), and
# bitrate. "rate", "channels" and "visqol_rate" are DERIVED below -- do not set
# them by hand.
SCENARIOS = {
    # -- 16 kHz mono speech ------------------------------------------------
    # ABR only tracks a target inside a narrow window here. Measured on this
    # corpus with scripts/validate_scenarios.py against the reference build
    # below: 12k -> +24.5%, 16k -> +11.1%, 20k -> +4.1%, 24k -> -4.7%,
    # 28k -> -11.8%, 32k -> -17.4%. Below ~20 kbps the encoder will not go any
    # lower on this content (a floor around 18 kbps, so a smaller target just
    # overshoots); above ~24 kbps it saturates. The ladder is 20k/24k, the
    # window's two ends.
    #
    # 16 kbps was the old telephony rung and is retired for overshooting it --
    # the mirror image of the 40 kbps scenario's -20% undershoot, and just as
    # uncloseable.
    "16k_mono_20k": {
        "mode": "speech",
        "corpus": "speech_clean_16k",
        "bitrate": 20,
        "vbr_q": 106,
        "thresh": 2.5},  # PROVISIONAL
    "16k_mono_24k": {
        "mode": "speech",
        "corpus": "speech_clean_16k",
        "bitrate": 24,
        "vbr_q": 163,
        "thresh": 3.0},  # PROVISIONAL
    # Deliberately at 24 kbps, the same rate and bitrate as 16k_mono_24k: the
    # only difference from it is the content, which is what makes the
    # clean-vs-degraded comparison readable. Degraded speech carries more bits
    # so it tracks slightly higher (measured +0.2% here vs -4.7% clean).
    "16k_mono_voip_24k": {
        "mode": "speech",
        "corpus": "speech_voip_16k",
        "bitrate": 24,
        "vbr_q": 166,
        "thresh": 2.5},  # PROVISIONAL
    # -- 24 kHz mono speech ------------------------------------------------
    # Scored in AUDIO mode (Zimtohrli at 48 kHz), not ViSQOL speech mode:
    # speech mode is 16 kHz and would band-limit the reference to 8 kHz,
    # hiding exactly the bandwidth this family exists to test.
    # Measured ABR reachability on this corpus (gate clips, via
    # scripts/validate_scenarios.py): 24k -> +0.4%, 28k -> -3.2%,
    # 32k -> -6.2%, 36k -> -12.6%, 40k -> -17.8%, 48k -> -25.5%. Same shape as
    # the 16 kHz family: a floor near 27 kbps and saturation past ~34, so the
    # ladder is 28k/32k. 40 kbps was tried and dropped -- shipping it would
    # repeat exactly the mistake 16k_mono_40k made.
    "24k_mono_28k": {
        "mode": "audio",
        "corpus": "speech_clean_24k",
        "bitrate": 28,
        "vbr_q": 132,
        "thresh": 3.0},  # PROVISIONAL
    "24k_mono_32k": {
        "mode": "audio",
        "corpus": "speech_clean_24k",
        "bitrate": 32,
        "vbr_q": 166,
        "thresh": 3.2},  # PROVISIONAL
    # -- 32 kHz stereo -----------------------------------------------------
    # 8 kbps/channel is HE-AAC's design floor. On the reference build AUTO
    # refuses HE below 24 kbps total and falls back to LC, which physically
    # cannot reach this rate (+28.5%, bottoming out near 20 kbps). AUTO only
    # escalates to HE-AAC v2 at <= 12 kbps total at 32 kHz, so 16 kbps does not
    # reach it. nschimme/faac#451 removes that floor and
    # AUTO resolves this to HE-AAC v1 at +11.9% -- measured, not assumed. The
    # scenario is therefore listed in PENDING_UPSTREAM in
    # scripts/validate_scenarios.py until that lands.
    "32k_stereo_16k": {
        "mode": "audio",
        "corpus": "audio_32k",
        "bitrate": 16,
        "vbr_q": 14,
        "thresh": 1.8},  # PROVISIONAL
    "32k_stereo_48k": {
        "mode": "audio",
        "corpus": "audio_32k",
        "bitrate": 48,
        "vbr_q": 75,
        "thresh": 3.0},  # PROVISIONAL
    # 64k and 80k exist to make the 32 kHz family measurable by BD-rate, which
    # needs four rungs at ONE object type. Probed against master rather than
    # derived: AUTO resolves 16k to LC, 24k and 32k to HE-AAC, and everything
    # from 48k up to LC again -- so HE here is a two-rung island and the usable
    # ladder is the LC one, 48/64/80/96. Delivered bitrate on the gate clips is
    # +8.7 / +8.5 / +6.6 / +5.2 percent, all well inside reach.
    "32k_stereo_64k": {
        "mode": "audio",
        "corpus": "audio_32k",
        "bitrate": 64,
        "vbr_q": 83,
        "thresh": 3.4},  # PROVISIONAL
    "32k_stereo_80k": {
        "mode": "audio",
        "corpus": "audio_32k",
        "bitrate": 80,
        "vbr_q": 120,
        "thresh": 3.7},  # PROVISIONAL
    "32k_stereo_96k": {
        "mode": "audio",
        "corpus": "audio_32k",
        "bitrate": 96,
        "vbr_q": 158,
        "thresh": 4.0},  # PROVISIONAL
    # -- 44.1 kHz stereo ---------------------------------------------------
    "44k1_stereo_64k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "bitrate": 64,
        "vbr_q": 76,
        "thresh": 3.5},  # PROVISIONAL
    "44k1_stereo_128k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "bitrate": 128,
        "vbr_q": 172,
        "thresh": 4.0},  # PROVISIONAL
    # 160k and 256k complete a four-rung LC ladder (128/160/192/256) so this
    # family is measurable by BD-rate. Probed against master: 64k and 96k
    # resolve to HE-AAC and everything from 128k up to LC, so the LC group is
    # the one that can reach four. Delivered bitrate +5.6 / +3.2 / +3.0 / +2.9
    # percent across those four.
    "44k1_stereo_160k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "bitrate": 160,
        "vbr_q": 255,
        "thresh": 4.1},  # PROVISIONAL
    "44k1_stereo_192k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "bitrate": 192,
        "vbr_q": 365,
        "thresh": 4.25},  # PROVISIONAL
    "44k1_stereo_256k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "bitrate": 256,
        "vbr_q": 718,
        "thresh": 4.3},  # PROVISIONAL
    # -- 48 kHz stereo -----------------------------------------------------
    # 8 kbps/channel at 48 kHz is where AUTO escalates to HE-AAC v2 (parametric
    # stereo) in ABR: probed on the gate clips it resolves to HE-AAC v2 here but
    # only to v1 at 32 and 44.1 kHz, so this is the family's PS scenario.
    # VBR does not reach PS on this build -- every -q from 1 up resolves to v1
    # -- so the vbr_q only matches the bitrate, not the object type. q=1 is
    # the bottom of the range: calibrate_vbr_q.py lands on 16.0 kbps there
    # (-0.1%), so there is no room to go lower if a build's curve shifts up.
    "48k_stereo_16k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 16,
        "vbr_q": 1,
        "thresh": 1.6},  # PROVISIONAL
    "48k_stereo_24k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 24,
        "vbr_q": 16,
        "thresh": 2.0},
    "48k_stereo_32k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 32,
        "vbr_q": 29,
        "thresh": 2.4},
    "48k_stereo_40k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 40,
        "vbr_q": 46,
        "thresh": 2.8},
    "48k_stereo_48k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 48,
        # Unreachable target -- see the module-level note above. Closest
        # achievable is HE-AAC's ceiling at q=75 (~41 kbps, -15%).
        "vbr_q": 64,
        "thresh": 3.0},
    "48k_stereo_64k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 64,
        "vbr_q": 75,
        "thresh": 3.5},
    # This rung places the HE/LC AUTO boundary between 0.67 x Fs and 1.0 x Fs per channel (AUTO resolves HE for rate-per-channel <= min(Fs,48000)).
    "48k_stereo_80k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 80,
        "vbr_q": 76,
        "thresh": 3.65},
    "48k_stereo_96k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 96,
        "vbr_q": 103,
        "thresh": 3.8},
    "48k_stereo_128k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 128,
        "vbr_q": 160,
        "thresh": 4.0},
    "48k_stereo_160k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 160,
        "vbr_q": 238,
        "thresh": 4.2},
    "48k_stereo_192k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 192,
        "vbr_q": 342,
        "thresh": 4.25},
    "48k_stereo_256k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 256,
        "vbr_q": 680,
        "thresh": 4.3},
    # The top of the format's usable range. On the reference build the -b
    # ceiling divides a per-channel bound by the channel count, so everything
    # above ~296 kbps silently collapses to the same 295.7 kbps stream (320k
    # -> -7.6%, 384k -> -23.0%, 448k -> -34.0% all produce identical output).
    # nschimme/faac#451 fixes that bound: 320k -> +2.2%, 384k -> +1.2%,
    # 448k -> -6.8%, so 448k becomes a viable rung too once it lands.
    "48k_stereo_320k": {
        "mode": "audio",
        "corpus": "audio_48k",
        "bitrate": 320,
        "vbr_q": 1323,
        "thresh": 4.3},  # PROVISIONAL
    # -- 44.1 kHz 5.1 surround --------------------------------------------
    "44k1_51_96k": {
        "mode": "audio",
        "corpus": "audio_51",
        "bitrate": 96,
        "vbr_q": 201,
        "thresh": 2.5},  # PROVISIONAL
    "44k1_51_448k": {
        "mode": "audio",
        "corpus": "audio_51",
        "bitrate": 448,
        "vbr_q": 3286,
        "thresh": 4.3},  # PROVISIONAL
    # -- xHE-AAC -----------------------------------------------------------
    # AUTO never picks xHE-AAC, so these name an object type, which every
    # other scenario must not. An encoder built without it skips them. The
    # stereo rungs span parametric stereo to plain SBR and make one BD-rate
    # ladder; the speech ones are where the speech mode works.
    "16k_mono_xhe_16k": {
        "mode": "speech",
        "corpus": "speech_clean_16k",
        "object_type": "xhe-aac",
        "bitrate": 16,
        "vbr_q": 44,
        "thresh": 2.5},  # PROVISIONAL
    # The lowest rates xHE-AAC is meant for, here and in the two ladders below.
    "24k_mono_xhe_6k": {
        "mode": "audio",
        "corpus": "speech_clean_24k",
        "object_type": "xhe-aac",
        "bitrate": 6,
        "vbr_q": 5,
        "thresh": 2.4},  # PROVISIONAL
    "24k_mono_xhe_24k": {
        "mode": "audio",
        "corpus": "speech_clean_24k",
        "object_type": "xhe-aac",
        "bitrate": 24,
        "vbr_q": 64,
        "thresh": 3.0},  # PROVISIONAL
    "24k_mono_xhe_40k": {
        "mode": "audio",
        "corpus": "speech_clean_24k",
        "object_type": "xhe-aac",
        "bitrate": 40,
        "vbr_q": 204,
        "thresh": 4.0},  # PROVISIONAL
    "24k_mono_music_xhe_6k": {
        "mode": "audio",
        "corpus": "audio_24k_mono",
        "object_type": "xhe-aac",
        "bitrate": 6,
        "vbr_q": 3,
        "thresh": 2.0},  # PROVISIONAL
    "24k_mono_music_xhe_24k": {
        "mode": "audio",
        "corpus": "audio_24k_mono",
        "object_type": "xhe-aac",
        "bitrate": 24,
        "vbr_q": 51,
        "thresh": 3.0},  # PROVISIONAL
    "24k_mono_music_xhe_40k": {
        "mode": "audio",
        "corpus": "audio_24k_mono",
        "object_type": "xhe-aac",
        "bitrate": 40,
        "vbr_q": 121,
        "thresh": 3.8},  # PROVISIONAL
    "44k1_stereo_xhe_12k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 12,
        "vbr_q": 2,
        "thresh": 2.0},  # PROVISIONAL
    "44k1_stereo_xhe_24k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 24,
        "vbr_q": 7,
        "thresh": 2.4},  # PROVISIONAL
    "44k1_stereo_xhe_32k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 32,
        "vbr_q": 15,
        "thresh": 2.8},  # PROVISIONAL
    "44k1_stereo_xhe_48k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 48,
        "vbr_q": 37,
        "thresh": 3.2},  # PROVISIONAL
    "44k1_stereo_xhe_64k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 64,
        "vbr_q": 66,
        "thresh": 3.6},  # PROVISIONAL
    # SBR stops at about 92k here: the last rate with it, the first without, and a high one.
    "44k1_stereo_xhe_88k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 88,
        "vbr_q": 84,
        "thresh": 3.9},  # PROVISIONAL
    "44k1_stereo_xhe_96k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 96,
        "vbr_q": 96,
        "thresh": 3.9},  # PROVISIONAL
    "44k1_stereo_xhe_128k": {
        "mode": "audio",
        "corpus": "audio_44k1",
        "object_type": "xhe-aac",
        "bitrate": 128,
        "vbr_q": 146,
        "thresh": 4.0}}  # PROVISIONAL

# Scoring rates are a property of the METRIC ENGINE, not of the content:
# ViSQOL speech mode is 16 kHz mono, ViSQOL audio / Zimtohrli are 48 kHz
# (ZIMT_RATE in phase2_mos.py). phase2 conforms both reference and degraded to
# this rate with the same call, so the comparison stays fair whatever the
# corpus rate is.
METRIC_RATE = {"speech": 16000, "audio": 48000}

# Derive rate/channels/visqol_rate so there is exactly one source of truth for
# each. Doing it here (rather than in every consumer) keeps cfg["rate"] and
# cfg["visqol_rate"] working for existing call sites.
for _name, _cfg in SCENARIOS.items():
    _corpus = CORPORA[_cfg["corpus"]]
    _cfg["rate"] = _corpus["rate"]
    _cfg["channels"] = _corpus["channels"]
    _cfg["visqol_rate"] = METRIC_RATE[_cfg["mode"]]
del _name, _cfg, _corpus


def corpus_is_visqol(corpus_key):
    """True if a speech-mode (ViSQOL) scenario scores this corpus. ViSQOL wants
    5-10 s clips, so only those corpora are looped/trimmed at build time; the
    Zimtohrli-scored ones keep their full originals."""
    return any(c["corpus"] == corpus_key and c["mode"] == "speech"
               for c in SCENARIOS.values())

# Small, fixed, reproducible subsets for fast iteration (`run_benchmark --gate`).
# Curated to span the strata that matter (percussive vs tonal music; chop/noise/
# echo speech across voices). Corpora sharing content share a list. Any
# scenario without an entry falls back to a deterministic even-spaced slice
# (see phase1_encode.gate_filter), so --gate always works. Clean speech uses
# its own fixed reference-file list below.
_MUSIC_GATE = [
    "sandman.16b48k.wav",          # percussive (LC-favoured)
    "08 velvet.wav",               # tonal/bright (HE-favoured)
    "21-classic.441.16b48k.wav",   # tonal classical (HE-favoured)
    "fms.wav",                     # mixed
    # Two clips from IgorCPBLT2020 that are popular in the HydrogenAudio
    # community for catching encoder bugs. Appended, not inserted:
    # setup_datasets builds the realistic throughput signals from [0] and [1].
    "03 eig.wav",
    "13 fatboy_30sec.wav",
]
_SPEECH_GATE = [
    "C_01_CHOP_FA.wav",
    "C_10_NOISE_MK.wav",
    "C_15_ECHO_FG.wav",
    "C_18_NOISE_ML.wav",
]
_SPEECH_CLEAN_GATE = [
    "R_01_CLIP_MK.wav",
    "R_01_COMPSPKR_FA.wav",
    "R_01_COMPSPKR_ML.wav",
    "R_01_ECHO_FG.wav",
]
_AUDIO_51_GATE = [
    "6_Channel_ID.wav",
]
# Gate clips are a property of the corpus, not of the scenario: every scenario
# reading the same directory gates on the same clips.
CORPUS_GATE = {
    "audio_48k": _MUSIC_GATE,
    "audio_44k1": _MUSIC_GATE,
    "audio_32k": _MUSIC_GATE,
    "audio_24k_mono": _MUSIC_GATE,
    "audio_51": _AUDIO_51_GATE,
    "speech_clean_16k": _SPEECH_CLEAN_GATE,
    "speech_clean_24k": _SPEECH_CLEAN_GATE,
    "speech_voip_16k": _SPEECH_GATE,
}
GATE_CLIPS = {
    _s: CORPUS_GATE[_c["corpus"]]
    for _s, _c in SCENARIOS.items()
    if _c["corpus"] in CORPUS_GATE}
GATE_FALLBACK_N = 4
