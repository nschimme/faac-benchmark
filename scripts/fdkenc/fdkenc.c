/*
 * fdkenc - Fraunhofer FDK AAC encoder wrapper: AAC-LC, HE-AAC v1 and v2, and
 * xHE-AAC.
 *
 * AOSP's external/aac holds two encoder libraries, one for xHE-AAC and one for
 * the other profiles. Both are linked in-process, and -aot picks between them.
 * libfaam muxes the access units into an .m4a with gapless metadata.
 *
 * Usage: fdkenc -ifile:<in.wav> -ofile:<out.m4a|out.aac> [-aot:2|5|29|42]
 *               [-br:<bps>] [-rap-ms:<ms>] [-v]
 *   -aot: 2 LC, 5 HE-AAC v1, 29 HE-AAC v2, 42 xHE-AAC (default).
 *   -br is in bits/s; default 96000. xHE-AAC needs a multiple of 2000.
 *   -rap-ms sets the distance of xHE-AAC random access points.
 *   An .aac output is ADTS, which xHE-AAC does not have.
 */

#define _POSIX_C_SOURCE 200809L
#define _FILE_OFFSET_BITS 64
#include <stdio.h>
#include <stdlib.h>
#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <strings.h>
#include <unistd.h>
#include "aacenc_lib.h"
#include "xHEAACEnc.h"
#include "faam.h"

static int32_t faam_read(void *user_data, void *buf, uint32_t bytes) {
    size_t n = fread(buf, 1, bytes, (FILE *)user_data);
    return ferror((FILE *)user_data) || n > INT32_MAX ? -1 : (int32_t)n;
}

static bool faam_seek(void *user_data, uint64_t offset) {
    return offset <= INT64_MAX && fseeko((FILE *)user_data, (off_t)offset, SEEK_SET) == 0;
}

static uint64_t faam_tell(void *user_data) {
    off_t pos = ftello((FILE *)user_data);
    return pos < 0 ? UINT64_MAX : (uint64_t)pos;
}

static int32_t faam_write(void *user_data, const void *buf, uint32_t bytes) {
    size_t w = fwrite(buf, 1, bytes, (FILE *)user_data);
    return w < bytes ? -1 : (int32_t)w;
}

static bool faam_flush(void *user_data) {
    return fflush((FILE *)user_data) == 0;
}

static faam_io make_file_io(FILE *f) {
    faam_io io;
    faam_io_init(&io, sizeof(io));
    io.user_data = f;
    io.read = faam_read;
    io.seek = faam_seek;
    io.tell = faam_tell;
    io.write = faam_write;
    io.flush = faam_flush;
    return io;
}

typedef struct {
    int16_t *pcm;               /* interleaved */
    uint32_t rate;
    uint16_t channels;
    uint64_t frames;
} wav_data;

/* What an encoder leaves for the muxer. Times are in samples at the rate of
 * the track. */
typedef struct {
    uint8_t *data;              /* access units back to back */
    uint64_t bytes, capacity;
    uint32_t *sizes;
    uint32_t count, sizes_capacity;
    uint8_t config[256];        /* AudioSpecificConfig */
    uint32_t config_bytes;
    uint32_t rate, frame_samples, priming;
    uint64_t audio, coded;      /* of the input, and with priming and padding */
} aac_stream;

static bool add_unit(aac_stream *s, const uint8_t *unit, uint32_t bytes) {
    if (s->count == s->sizes_capacity) {
        uint32_t capacity = s->sizes_capacity ? s->sizes_capacity * 2 : 4096;
        uint32_t *grown = realloc(s->sizes, capacity * sizeof(*grown));
        if (!grown) return false;
        s->sizes = grown;
        s->sizes_capacity = capacity;
    }
    if (bytes > s->capacity - s->bytes) {
        uint64_t capacity = s->capacity ? s->capacity * 2 : 65536;
        while (capacity < s->bytes + bytes) capacity *= 2;
        uint8_t *grown = realloc(s->data, capacity);
        if (!grown) return false;
        s->data = grown;
        s->capacity = capacity;
    }
    memcpy(s->data + s->bytes, unit, bytes);
    s->bytes += bytes;
    s->sizes[s->count++] = bytes;
    return true;
}

static bool read_wav(const char *path, wav_data *wav) {
    FILE *f = fopen(path, "rb");
    if (!f) return false;
    uint8_t hdr[12];
    if (fread(hdr, 1, 12, f) < 12 || memcmp(hdr, "RIFF", 4) || memcmp(hdr + 8, "WAVE", 4)) {
        fclose(f); return false;
    }
    uint32_t data_bytes = 0;
    long data_off = 0;
    uint16_t bits = 16;
    while (!feof(f)) {
        char id[4];
        uint32_t sz = 0;
        if (fread(id, 1, 4, f) < 4 || fread(&sz, 1, 4, f) < 4) break;
        if (!memcmp(id, "fmt ", 4)) {
            uint8_t fmt[16];
            if (fread(fmt, 1, 16, f) < 16) { fclose(f); return false; }
            wav->channels = fmt[2] | (fmt[3] << 8);
            wav->rate = fmt[4] | (fmt[5] << 8) | (fmt[6] << 16) | ((uint32_t)fmt[7] << 24);
            bits = fmt[14] | (fmt[15] << 8);
            /* The header of multichannel files is longer. */
            fseek(f, ((sz + 1) & ~1) - 16, SEEK_CUR);
        } else if (!memcmp(id, "data", 4)) {
            data_bytes = sz;
            data_off = ftell(f);
            break;
        } else {
            fseek(f, (sz + 1) & ~1, SEEK_CUR);
        }
    }
    if (!data_bytes || bits != 16 || !wav->channels || !wav->rate) { fclose(f); return false; }
    fseek(f, data_off, SEEK_SET);
    int16_t *pcm = malloc((size_t)data_bytes);
    if (!pcm || fread(pcm, 1, data_bytes, f) != data_bytes) { free(pcm); fclose(f); return false; }
    fclose(f);
    wav->pcm = pcm;
    wav->frames = data_bytes / 2 / wav->channels;
    return true;
}

static bool encode_aac(const wav_data *wav, int aot, int bitrate, bool adts, aac_stream *s) {
    /* In WAV order the library takes 7.1 with back speakers as a mode of its own. */
    static const int modes[] = { 0, MODE_1, MODE_2, MODE_1_2, MODE_1_2_1, MODE_1_2_2, MODE_1_2_2_1, 0,
                                 MODE_7_1_REAR_SURROUND };
    int mode = wav->channels < sizeof(modes) / sizeof(modes[0]) ? modes[wav->channels] : 0;
    HANDLE_AACENCODER enc = NULL;
    if (!mode || aacEncOpen(&enc, 0, wav->channels) != AACENC_OK) {
        fprintf(stderr, "cannot encode %u channels\n", wav->channels);
        return false;
    }
    const struct { AACENC_PARAM param; UINT value; const char *name; } params[] = {
        { AACENC_AOT, (UINT)aot, "object type" },
        { AACENC_SAMPLERATE, wav->rate, "sample rate" },
        { AACENC_CHANNELMODE, (UINT)mode, "channel mode" },
        { AACENC_CHANNELORDER, 1, "WAV channel order" },
        { AACENC_BITRATE, (UINT)bitrate, "bitrate" },
        { AACENC_AFTERBURNER, 1, "afterburner" },
        { AACENC_SIGNALING_MODE, adts ? 0 : 2, "SBR signaling" },
        { AACENC_TRANSMUX, adts ? TT_MP4_ADTS : TT_MP4_RAW, "transport" },
    };
    for (size_t i = 0; i < sizeof(params) / sizeof(params[0]); i++)
        if (aacEncoder_SetParam(enc, params[i].param, params[i].value) != AACENC_OK) {
            fprintf(stderr, "%s refused\n", params[i].name);
            return false;
        }
    AACENC_InfoStruct info;
    AACENC_ERROR rc = aacEncEncode(enc, NULL, NULL, NULL, NULL);
    if (rc != AACENC_OK || aacEncInfo(enc, &info) != AACENC_OK) {
        fprintf(stderr, "configuration refused (0x%x)\n", (unsigned)rc);
        return false;
    }

    /* With SBR the track runs at the core rate, as fdkaac and faac write it. */
    uint32_t ratio = info.frameLength > 1024 ? 2 : 1;
    s->rate = wav->rate / ratio;
    s->frame_samples = info.frameLength / ratio;
    s->priming = info.nDelayCore / ratio;
    s->audio = (wav->frames + ratio - 1) / ratio;
    s->config_bytes = info.confSize;
    memcpy(s->config, info.confBuf, info.confSize);

    uint8_t *out = malloc(info.maxOutBufBytes);
    if (!out) return false;
    uint64_t left = wav->frames * wav->channels;
    int16_t *next = wav->pcm;
    for (;;) {
        INT want = (INT)(info.frameLength * wav->channels);
        INT n = left > (uint64_t)want ? want : (INT)left;
        void *in_buf = next, *out_buf = out;
        INT in_id = IN_AUDIO_DATA, in_size = n * 2, in_el = 2;
        INT out_id = OUT_BITSTREAM_DATA, out_size = (INT)info.maxOutBufBytes, out_el = 1;
        AACENC_BufDesc in = { 1, &in_buf, &in_id, &in_size, &in_el };
        AACENC_BufDesc bits = { 1, &out_buf, &out_id, &out_size, &out_el };
        AACENC_InArgs args = { n ? n : -1, 0 }; /* -1 drains the encoder */
        AACENC_OutArgs done = { 0 };
        rc = aacEncEncode(enc, &in, &bits, &args, &done);
        if (rc == AACENC_ENCODE_EOF) break;
        if (rc != AACENC_OK) {
            fprintf(stderr, "encoding failed (0x%x)\n", (unsigned)rc);
            return false;
        }
        next += done.numInSamples;
        left -= (uint64_t)done.numInSamples;
        if (done.numOutBytes > 0 && !add_unit(s, out, (uint32_t)done.numOutBytes)) return false;
    }
    s->coded = (uint64_t)s->count * s->frame_samples;
    free(out);
    aacEncClose(&enc);
    return true;
}

static const char *rc_name(int rc) {
    static const struct { int v; const char *n; } names[] = {
        { IIS_XHEAACENC_NO_ERROR, "NO_ERROR" },
        { IIS_XHEAACENC_WARNING_INVALID_CONFIG, "WARNING_INVALID_CONFIG" },
        { IIS_XHEAACENC_ERROR_MEMORY, "ERROR_MEMORY" },
        { IIS_XHEAACENC_ERROR_INITIALIZATION, "ERROR_INITIALIZATION" },
        { IIS_XHEAACENC_ERROR_INVALID_PARAM, "ERROR_INVALID_PARAM" },
        { IIS_XHEAACENC_ERROR_INVALID_VALUE, "ERROR_INVALID_VALUE" },
        { IIS_XHEAACENC_ERROR_INVALID_CONFIG, "ERROR_INVALID_CONFIG" },
        { IIS_XHEAACENC_ERROR_PARAM_AOT, "ERROR_PARAM_AOT" },
        { IIS_XHEAACENC_ERROR_PARAM_BITRATE, "ERROR_PARAM_BITRATE" },
        { IIS_XHEAACENC_ERROR_PARAM_NO_LOUDNESS_PROVIDED, "ERROR_PARAM_NO_LOUDNESS_PROVIDED" },
        { IIS_XHEAACENC_ERROR_PARAM_LOUDNESS_DATA, "ERROR_PARAM_LOUDNESS_DATA" },
        { IIS_XHEAACENC_ERROR_CONFIG_NOT_FINALIZED, "ERROR_CONFIG_NOT_FINALIZED" },
    };
    for (size_t i = 0; i < sizeof(names) / sizeof(names[0]); i++)
        if (names[i].v == rc) return names[i].n;
    return "other";
}

static bool encode_xhe(const wav_data *wav, int bitrate, int rap_ms, aac_stream *s) {
    const uint32_t sr = wav->rate;
    const uint16_t ch = wav->channels;
    const uint64_t total_frames = wav->frames;
    if (ch != 1 && ch != 2) { fprintf(stderr, "xHE-AAC supports mono/stereo only (got %u ch)\n", ch); return false; }
    float *pcm = malloc(total_frames * ch * sizeof(float));
    if (!pcm) return false;
    for (uint64_t i = 0; i < total_frames * ch; i++) pcm[i] = wav->pcm[i] / 32768.0f;
    IIS_XHEAACENC_CHANNELCONFIG chcfg = ch == 1 ? IIS_XHEAACENC_CHANNELCONFIG_MONO : IIS_XHEAACENC_CHANNELCONFIG_STEREO;

    /* Pass 1: loudness measurement over the whole clip. */
    IIS_XHEAACENC_LOUDNESS_SETUP setup = {
        .sampleRate = sr,
        .channelConfig = chcfg,
        .audioInputLengthSamples = total_frames,
        .audioInputLengthAvailable = 1,
    };
    IIS_XHEAACENC_LOUDNESS_INSTANCE_HANDLE h_loud = NULL;
    IIS_XHEAACENC_RETURN_CODE rc = IIS_xHEAACEnc_Loudness_Open(&h_loud, setup);
    if (rc) { fprintf(stderr, "Loudness_Open: %s (%d)\n", rc_name(rc), rc); return false; }
    rc = IIS_xHEAACEnc_Loudness_Measure(h_loud, pcm, (int)(total_frames * ch));
    if (rc) { fprintf(stderr, "Loudness_Measure: %s (%d)\n", rc_name(rc), rc); return false; }
    unsigned char const *loud_bytes = NULL;
    unsigned int loud_len = 0;
    rc = IIS_xHEAACEnc_Loudness_Export(h_loud, &loud_bytes, &loud_len);
    if (rc) { fprintf(stderr, "Loudness_Export: %s (%d)\n", rc_name(rc), rc); return false; }

    /* Pass 2: fresh loudness instance, imported data, then the encoder config. */
    IIS_xHEAACEnc_Loudness_Delete(h_loud);
    h_loud = NULL;
    rc = IIS_xHEAACEnc_Loudness_Open(&h_loud, setup);
    if (rc) { fprintf(stderr, "Loudness_Open(2): %s (%d)\n", rc_name(rc), rc); return false; }
    rc = IIS_xHEAACEnc_Loudness_Import(h_loud, loud_bytes, loud_len);
    if (rc) { fprintf(stderr, "Loudness_Import: %s (%d)\n", rc_name(rc), rc); return false; }

    IIS_XHEAACENC_CONFIG_INSTANCE_HANDLE h_cfg = NULL;
    rc = IIS_xHEAACEnc_Config_Open(&h_cfg, sr, chcfg);
    if (rc) { fprintf(stderr, "Config_Open: %s (%d)\n", rc_name(rc), rc); return false; }
#define ADD_INT(tag, val) do { rc = IIS_xHEAACEnc_Config_AddParamValueInt(h_cfg, tag, val); \
    if (rc) { fprintf(stderr, "config %s: %s (%d)\n", #tag, rc_name(rc), rc); return false; } } while (0)
    ADD_INT(IIS_XHEAACENC_PARAMETER_AOT, IIS_XHEAACENC_AOT_USAC);
    ADD_INT(IIS_XHEAACENC_PARAMETER_BITRATEMODE, IIS_XHEAACENC_BITRATEMODE_CBR);
    ADD_INT(IIS_XHEAACENC_PARAMETER_BITRATE, bitrate);
    ADD_INT(IIS_XHEAACENC_PARAMETER_TRANSPORTFORMAT, 0);
    ADD_INT(IIS_XHEAACENC_PARAMETER_STREAMID, 0);
    if (rap_ms > 0) {
        ADD_INT(IIS_XHEAACENC_PARAMETER_RAP_OCCURRENCE, IIS_XHEAACENC_RAP_OCCURRENCE_CONSTANT_INTERVAL);
        ADD_INT(IIS_XHEAACENC_PARAMETER_RAP_INTERVAL_MS, rap_ms);
    }
#undef ADD_INT
    rc = IIS_xHEAACEnc_Config_AddParamValuePointer(h_cfg, IIS_XHEAACENC_PARAMETER_LOUDNESS_DATA, h_loud);
    if (rc) { fprintf(stderr, "loudness data: %s (%d)\n", rc_name(rc), rc); return false; }
    rc = IIS_xHEAACEnc_Config_Finalize(h_cfg);
    if (rc) { fprintf(stderr, "Config_Finalize: %s (%d)\n", rc_name(rc), rc); return false; }

    IIS_XHEAACENC_INSTANCE_HANDLE h_enc = NULL;
    rc = IIS_xHEAACEnc_Open(&h_enc, h_cfg);
    if (rc) { fprintf(stderr, "Open: %s (%d)\n", rc_name(rc), rc); return false; }

#define GET_INT(tag, var) do { int v = 0; rc = IIS_xHEAACEnc_GetParam(h_enc, tag, IIS_XHEAACENC_PARAM_INT, &v, sizeof(v)); \
    if (rc) { fprintf(stderr, "GetParam %s: %s (%d)\n", #tag, rc_name(rc), rc); return false; } var = v; } while (0)
    int frame_samples = 1024, out_rate = (int)sr, priming = 0, min_out = 0;
    GET_INT(IIS_XHEAACENC_PARAMETER_FRAMESAMPLES, frame_samples);
    GET_INT(IIS_XHEAACENC_PARAMETER_OUTSAMPLERATE, out_rate);
    GET_INT(IIS_XHEAACENC_PARAMETER_PRIMING, priming);
    GET_INT(IIS_XHEAACENC_PARAMETER_MIN_OUTBUF_SIZE, min_out);
#undef GET_INT

    IIS_XHEAACENC_ASCINFO asc;
    rc = IIS_xHEAACEnc_GetAscInfo(h_enc, &asc);
    if (rc) { fprintf(stderr, "GetAscInfo: %s (%d)\n", rc_name(rc), rc); return false; }
    uint32_t asc_len = (asc.ascSizeBits + 7) / 8;
    if (!asc_len || asc_len > sizeof(s->config)) { fprintf(stderr, "bad ASC size %u\n", asc.ascSizeBits); return false; }

    uint32_t outcap = min_out > 0 ? (uint32_t)min_out : 65536;
    uint8_t *obuf = malloc(outcap);
    uint64_t total_valid = 0;
    if (!obuf) return false;

    float *in = pcm;
    uint64_t remaining = total_frames * ch;   /* interleaved samples left */
    while (remaining > 0) {
        int samples_next = 0;
        rc = IIS_xHEAACEnc_GetParam(h_enc, IIS_XHEAACENC_PARAMETER_SAMPLES_NEXT, IIS_XHEAACENC_PARAM_INT, &samples_next, sizeof(samples_next));
        if (rc || samples_next <= 0) { fprintf(stderr, "SAMPLES_NEXT: %s (%d)\n", rc_name(rc), rc); return false; }
        uint32_t n = remaining < (uint64_t)samples_next ? (uint32_t)remaining : (uint32_t)samples_next;
        int outbytes = 0;
        IIS_XHEAACENC_AUINFO au;
        rc = IIS_xHEAACEnc_EncodeFrame(h_enc, in, (int)n, obuf, &outbytes, outcap, &au);
        if (rc) { fprintf(stderr, "EncodeFrame(n=%u): %s (%d)\n", n, rc_name(rc), rc); return false; }
        if (outbytes <= 0) continue;
        if (!add_unit(s, obuf, (uint32_t)outbytes)) return false;
        total_valid += au.auSamplesValid;
        in += n;
        remaining -= n;
    }

    /* Flush: zero-sample calls drive the encoder through FLUSHING to close. */
    IIS_XHEAACENC_ENCODER_STATE state;
    int flush_guard = 0;
    do {
        int outbytes = 0;
        IIS_XHEAACENC_AUINFO au;
        rc = IIS_xHEAACEnc_EncodeFrame(h_enc, pcm, 0, obuf, &outbytes, outcap, &au);
        if (rc) { fprintf(stderr, "flush EncodeFrame: %s (%d)\n", rc_name(rc), rc); return false; }
        if (outbytes > 0) {
            if (!add_unit(s, obuf, (uint32_t)outbytes)) return false;
            total_valid += au.auSamplesValid;
        }
        rc = IIS_xHEAACEnc_GetEncoderState(h_enc, &state);
    } while (rc == IIS_XHEAACENC_NO_ERROR && state != IIS_XHEAACENC_ENCODER_STATE_READY_TO_CLOSE && ++flush_guard < 1000);
    s->rate = (uint32_t)out_rate;
    s->frame_samples = (uint32_t)frame_samples;
    s->priming = (uint32_t)priming;
    /* The encoder resamples low input rates; the track runs at its rate. */
    s->audio = (total_frames * (uint64_t)out_rate + sr / 2) / sr;
    s->coded = total_valid;
    s->config_bytes = asc_len;
    memcpy(s->config, asc.ascBuffer, asc_len);
    IIS_xHEAACEnc_Delete(h_enc);
    IIS_xHEAACEnc_Config_Delete(h_cfg);
    IIS_xHEAACEnc_Loudness_Delete(h_loud);
    free(pcm);
    free(obuf);
    return true;
}

static bool write_m4a(const char *path, const aac_stream *s, uint16_t channels) {
    FILE *f = fopen(path, "w+b");
    if (!f) { fprintf(stderr, "cannot open %s\n", path); return false; }
    faam_io io = make_file_io(f);
    faam_gapless_info gapless;
    memset(&gapless, 0, sizeof(gapless));
    gapless.struct_size = sizeof(gapless);
    gapless.encoder_delay = s->priming;
    gapless.total_samples = (uint32_t)s->audio;
    if (s->coded > s->audio + s->priming)
        gapless.end_padding = (uint32_t)(s->coded - s->audio - s->priming);
    faam_track_config track;
    faam_track_config_init(&track, sizeof(track));
    track.codec_id = FAAM_CODEC_AAC;
    track.track_type = FAAM_TRACK_AUDIO;
    track.timescale = s->rate;
    track.sample_rate = s->rate;
    track.channels = channels;
    track.codec_data = s->config;
    track.codec_data_len = s->config_bytes;
    track.gapless = &gapless;
    faam_muxer_config config;
    faam_muxer_config_init(&config, sizeof(config));
    config.flags = FAAM_MUXER_FASTSTART;
    config.num_tracks = 1;
    config.tracks = &track;
    config.gapless = &gapless;
    faam_muxer *muxer = NULL;
    uint32_t track_id = 0;
    faam_status st = faam_muxer_open(&config, &io, &muxer);
    if (st == FAAM_OK) faam_muxer_get_track_id(muxer, 0, &track_id);
    const uint8_t *unit = s->data;
    for (uint32_t i = 0; st == FAAM_OK && i < s->count; unit += s->sizes[i++])
        st = faam_muxer_write_frame(muxer, track_id, unit, s->sizes[i], s->frame_samples, 0, FAAM_FRAME_KEYFRAME);
    if (st == FAAM_OK) st = faam_muxer_finalize(muxer);
    if (st != FAAM_OK) fprintf(stderr, "muxing failed: %s\n", faam_strerror(st));
    if (muxer) faam_muxer_close(&muxer);
    return fclose(f) == 0 && st == FAAM_OK;
}

static bool write_adts(const char *path, const aac_stream *s) {
    FILE *f = fopen(path, "wb");
    if (!f) { fprintf(stderr, "cannot open %s\n", path); return false; }
    bool ok = fwrite(s->data, 1, s->bytes, f) == s->bytes;
    return fclose(f) == 0 && ok;
}

int main(int argc, char **argv) {
    const char *in_path = NULL, *out_path = NULL;
    int aot = 42, bitrate = 96000, rap_ms = 0;
    for (int i = 1; i < argc; i++) {
        if (!strncmp(argv[i], "-ifile:", 7)) in_path = argv[i] + 7;
        else if (!strncmp(argv[i], "-ofile:", 7)) out_path = argv[i] + 7;
        else if (!strncmp(argv[i], "-aot:", 5)) aot = atoi(argv[i] + 5);
        else if (!strncmp(argv[i], "-br:", 4)) bitrate = atoi(argv[i] + 4);
        else if (!strncmp(argv[i], "-rap-ms:", 8)) rap_ms = atoi(argv[i] + 8);
        else if (!strcmp(argv[i], "-v") || !strcmp(argv[i], "--version")) {
            printf("fdkenc (FDK AAC, AOSP %s)\n", FDK_AOSP_DATE);
            return 0;
        } else {
            fprintf(stderr, "unknown argument: %s\n", argv[i]);
            return 2;
        }
    }
    if (!in_path || !out_path || (aot != 2 && aot != 5 && aot != 29 && aot != 42)) {
        fprintf(stderr, "usage: fdkenc -ifile:<in.wav> -ofile:<out.m4a|out.aac> [-aot:2|5|29|42] [-br:<bps>] [-rap-ms:<ms>]\n");
        return 2;
    }
    size_t len = strlen(out_path);
    bool adts = len > 4 && !strcasecmp(out_path + len - 4, ".aac");
    if (adts && aot == 42) { fprintf(stderr, "xHE-AAC has no ADTS\n"); return 2; }

    wav_data wav = { 0 };
    if (!read_wav(in_path, &wav)) { fprintf(stderr, "cannot read 16-bit PCM WAV %s\n", in_path); return 1; }
    aac_stream stream = { 0 };
    if (!(aot == 42 ? encode_xhe(&wav, bitrate, rap_ms, &stream) : encode_aac(&wav, aot, bitrate, adts, &stream)) ||
        !(adts ? write_adts(out_path, &stream) : write_m4a(out_path, &stream, wav.channels)))
        return 1;
    printf("aot=%d rate=%u ch=%u frames=%u priming=%u\n", aot, stream.rate, wav.channels, stream.count, stream.priming);
    free(wav.pcm);
    free(stream.data);
    free(stream.sizes);
    return 0;
}
