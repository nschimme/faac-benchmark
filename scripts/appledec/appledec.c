/* appledec: decode a faac AAC-ELD (AOT 39) MP4/M4A stream with Apple
 * AudioToolbox (macOS only).
 *
 * Self-contained MP4 parser (no FAAM): reads the audio track's samples and
 * esds box from the stsd, decodes packet-by-packet via AudioCodec, and writes
 * raw untrimmed float32 PCM (like fdkdec --raw) plus a stats line. Only the
 * ELD families are supported -- LC/plain AAC streams are not handled.
 *
 * Usage:
 *   appledec in.m4a out.wav
 *   appledec -v / --version
 */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <math.h>
#include <AudioToolbox/AudioToolbox.h>

#define AOT_ELD_ASC_TYPE 'aace'

static uint32_t rd32(const uint8_t *p) {
    return (uint32_t)p[0] << 24 | (uint32_t)p[1] << 16 | (uint32_t)p[2] << 8 | (uint32_t)p[3];
}

static uint16_t rd16(const uint8_t *p) {
    return (uint16_t)(p[0] << 8 | p[1]);
}

/* Returns the content pointer of the first box of the given type. */
static const uint8_t *find_box(const uint8_t *data, size_t len, const char *type, size_t *out_len) {
    size_t i = 0;
    while (i + 8 <= len) {
        uint32_t size = rd32(data + i);
        uint32_t tag = (uint32_t)data[i + 4] << 24 | (uint32_t)data[i + 5] << 16 |
                       (uint32_t)data[i + 6] << 8 | (uint32_t)data[i + 7];
        uint32_t want = (uint32_t)((uint8_t)type[0] << 24 | (uint8_t)type[1] << 16 |
                                  (uint8_t)type[2] << 8 | (uint8_t)type[3]);
        if (size < 8 || i + size > len) return NULL;
        if (tag == want) { *out_len = size - 8; return data + i + 8; }
        i += size;
    }
    return NULL;
}

/* Descriptor size encoding: 3 bytes with 0x80 set, then 1 byte. */
static uint32_t desc_size(const uint8_t *buf, size_t tag_index) {
    return ((uint32_t)buf[tag_index + 1] & 0x7f) << 21 |
           ((uint32_t)buf[tag_index + 2] & 0x7f) << 14 |
           ((uint32_t)buf[tag_index + 3] & 0x7f) << 7 |
           ((uint32_t)buf[tag_index + 4] & 0x7f);
}

/* Find the AACSpecificConfig (tag-5) payload in an esds box's content.
 * Returns the payload pointer; *payload_len is the payload size.
 * faac writes tag-5 inside the tag-4 payload of the tag-3 descriptor
 * (3 zeros, tag-4, tag-6); a top-level tag-5 is also accepted. */
static const uint8_t *find_aac_config(const uint8_t *esds_content, size_t len, uint32_t *payload_len) {
    /* top-level tag-5 */
    if (len >= 9 && esds_content[4] == 5) {
        uint32_t size = desc_size(esds_content, 4);
        if (4 + 5 + size <= len) { *payload_len = size; return esds_content + 9; }
        return NULL;
    }
    /* tag-3 container */
    if (len < 9 || esds_content[4] != 3) return NULL;
    uint32_t size = desc_size(esds_content, 4);
    if (4 + 5 + size > len || size < 3) return NULL;
    const uint8_t *p = esds_content + 9;
    if (p[0] || p[1] || p[2]) return NULL; /* faac writes 3 zeros */
    if (p[3] != 4) return NULL;
    uint32_t size4 = desc_size(p, 3);
    if (3 + 5 + size4 > size) return NULL;
    const uint8_t *p4 = p + 8; /* tag-4 payload */
    if (size4 < 13 + 5) return NULL; /* objectType(1) streamType(1) bufferSizeDB(3)
                                       max_bitrate(4) avg_bitrate(4), then the tag-5
                                       descriptor (5 bytes) */
    const uint8_t *p5 = p4 + 13;
    if (p5[0] != 5) return NULL;
    uint32_t size5 = desc_size(p4, 13);
    if (13 + 5 + size5 > size4) return NULL;
    *payload_len = size5;
    return p5 + 5;
}

/* Frame length from the ELD ASC: bit 19 (frame_length_short) is 480 when
 * set, 512 otherwise. */
static uint32_t eld_frame_length(const uint8_t *asc, uint32_t len) {
    if (len < 3) return 512;
    return ((asc[2] >> 4) & 1) ? 480 : 512;
}

static void write_wav(const char *path, const float *data, size_t frames, int sample_rate, int channels) {
    uint32_t data_size = (uint32_t)frames * (size_t)channels * 4;
    uint32_t wav_size = 36 + data_size;
    FILE *f = fopen(path, "wb");
    fwrite("RIFF", 1, 4, f);
    fwrite(&wav_size, 4, 1, f);
    fwrite("WAVE", 1, 4, f);
    fwrite("fmt ", 1, 4, f);
    uint32_t s = 16;
    fwrite(&s, 4, 1, f);
    uint16_t audio_format = 3;
    uint16_t ch = (uint16_t)channels;
    uint32_t rate = (uint32_t)sample_rate;
    uint32_t byte_rate = rate * (uint32_t)channels * 4;
    uint16_t block_align = (uint16_t)(channels * 4);
    uint16_t bits = 32;
    fwrite(&audio_format, 2, 1, f);
    fwrite(&ch, 2, 1, f);
    fwrite(&rate, 4, 1, f);
    fwrite(&byte_rate, 4, 1, f);
    fwrite(&block_align, 2, 1, f);
    fwrite(&bits, 2, 1, f);
    fwrite("data", 1, 4, f);
    fwrite(&data_size, 4, 1, f);
    fwrite(data, 4, (size_t)data_size / 4, f);
    fclose(f);
}

int main(int argc, const char **argv) {
    if (argc >= 2 && (!strcmp(argv[1], "-v") || !strcmp(argv[1], "--version"))) {
        printf("appledec (Apple AudioToolbox)\n");
        return 0;
    }
    if (argc < 3) {
        fprintf(stderr, "usage: appledec in.m4a out.wav\n");
        return 2;
    }

    FILE *f = fopen(argv[1], "rb");
    if (!f) { fprintf(stderr, "cannot open %s\n", argv[1]); return 1; }
    fseek(f, 0, SEEK_END); size_t fsize = (size_t)ftell(f); fseek(f, 0, SEEK_SET);
    uint8_t *file = malloc(fsize);
    if (!file || fread(file, 1, fsize, f) != fsize) { free(file); fclose(f); return 1; }
    fclose(f);

    size_t moov_len, trak_len, mdia_len, minf_len, stbl_len, stsz_len, stsd_len, mdat_len;
    const uint8_t *moov = find_box(file, fsize, "moov", &moov_len);
    if (!moov) { fprintf(stderr, "no moov\n"); free(file); return 1; }
    const uint8_t *trak = find_box(moov, moov_len, "trak", &trak_len);
    const uint8_t *mdia = trak ? find_box(trak, trak_len, "mdia", &mdia_len) : NULL;
    const uint8_t *minf = mdia ? find_box(mdia, mdia_len, "minf", &minf_len) : NULL;
    const uint8_t *stbl = minf ? find_box(minf, minf_len, "stbl", &stbl_len) : NULL;
    const uint8_t *stsz = stbl ? find_box(stbl, stbl_len, "stsz", &stsz_len) : NULL;
    const uint8_t *stsd = stbl ? find_box(stbl, stbl_len, "stsd", &stsd_len) : NULL;
    const uint8_t *mdat = find_box(file, fsize, "mdat", &mdat_len);
    if (!trak || !mdia || !minf || !stbl || !stsz || !stsd || !mdat) {
        fprintf(stderr, "no audio track / sample sizes / esds / mdat\n");
        free(file); return 1;
    }

    /* Sample sizes and offsets (single-chunk layout, like the other ELD muxes). */
    uint32_t count = rd32(stsz + 8);
    uint32_t *sizes = malloc((size_t)count * sizeof(uint32_t));
    for (uint32_t i = 0; i < count; i++) sizes[i] = rd32(stsz + 12 + (size_t)i * 4);
    uint32_t *offsets = malloc((size_t)count * sizeof(uint32_t));
    uint32_t off = 0;
    for (uint32_t i = 0; i < count; i++) { offsets[i] = off; off += sizes[i]; }

    /* mp4a entry (first of stsd, must be the audio track). */
    size_t mp4a_size = rd32(stsd + 8);
    const uint8_t *mp4a = stsd + 16; /* after entry size (4) + 'mp4a' (4) */
    if (mp4a_size < 36 || mp4a_size > (size_t)(stsd_len - 8)) {
        fprintf(stderr, "bad mp4a size %zu\n", mp4a_size); free(file); free(sizes); free(offsets); return 1;
    }
    if (strncmp((const char *)mp4a - 4, "mp4a", 4)) {
        fprintf(stderr, "no mp4a entry\n"); free(file); free(sizes); free(offsets); return 1;
    }
    uint16_t channels = rd16(mp4a + 16);
    if (channels < 1 || channels > 16) { fprintf(stderr, "unsupported channel count %u\n", channels); free(file); free(sizes); free(offsets); return 1; }

    size_t esds_size = rd32(mp4a + 28);
    if (esds_size < 8 || esds_size > mp4a_size) {
        fprintf(stderr, "bad esds size %zu\n", esds_size); free(file); free(sizes); free(offsets); return 1;
    }
    const uint8_t *esds = mp4a + 28;
    /* esds box: header(8) + content(45). Validate size and parse tag-5. */
    if (esds_size < 8 + 5) { fprintf(stderr, "esds box too small\n"); free(file); free(sizes); free(offsets); return 1; }
    uint32_t asc_len = 0;
    const uint8_t *asc = find_aac_config(esds + 8, esds_size - 8, &asc_len);
    if (!asc) { fprintf(stderr, "no AAC config (tag-5 descriptor) in esds\n"); free(file); free(sizes); free(offsets); return 1; }
    uint32_t frame_length = eld_frame_length(asc, asc_len);

    uint8_t *esds_box = malloc(esds_size);
    memcpy(esds_box, esds, esds_size);

    /* Locate the Apple ELD codec component. */
    static const struct { const char *name; uint32_t subtype; } subs[] = {
        { "aace", 'aace' }, { "aacf", 'aacf' }, { "aacg", 'aacg' }, { "aacp", 'aacp' },
    };
    AudioComponent component = NULL;
    int matched = -1;
    for (size_t i = 0; i < sizeof(subs) / sizeof(subs[0]); i++) {
        AudioComponentDescription desc = {0};
        desc.componentType = kAudioDecoderComponentType;
        desc.componentSubType = subs[i].subtype;
        desc.componentManufacturer = 0;
        component = AudioComponentFindNext(NULL, &desc);
        if (component) { matched = (int)i; break; }
    }
    if (!component) {
        fprintf(stderr, "no Apple ELD AAC decoder component found (aace/aacf/aacg/aacp)\n");
        free(file); free(sizes); free(offsets); free(esds_box); return 1;
    }

    AudioCodec codec = NULL;
    if (AudioComponentInstanceNew(component, &codec) != noErr || !codec) {
        fprintf(stderr, "AudioComponentInstanceNew failed\n");
        free(file); free(sizes); free(offsets); free(esds_box); return 1;
    }

    AudioStreamBasicDescription inFmt = {0};
    inFmt.mFormatID = subs[matched].subtype;
    inFmt.mFormatFlags = 0;
    inFmt.mBytesPerPacket = 0;
    inFmt.mFramesPerPacket = frame_length;
    inFmt.mChannelsPerFrame = channels;
    inFmt.mBitsPerChannel = 0;
    inFmt.mSampleRate = 0;
    inFmt.mBytesPerFrame = 0;
    inFmt.mReserved = 0;

    AudioStreamBasicDescription outFmt = {0};
    outFmt.mFormatID = kAudioFormatLinearPCM;
    outFmt.mFormatFlags = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked;
    outFmt.mBytesPerPacket = (uint32_t)channels * 4;
    outFmt.mFramesPerPacket = 1;
    outFmt.mChannelsPerFrame = channels;
    outFmt.mBitsPerChannel = 32;
    outFmt.mSampleRate = 0;
    outFmt.mBytesPerFrame = (uint32_t)channels * 4;
    outFmt.mReserved = 0;

    OSStatus st = AudioCodecInitialize(codec, &inFmt, &outFmt, esds_box, (UInt32)esds_size);
    if (st != noErr) {
        fprintf(stderr, "AudioCodecInitialize failed (st=%d)\n", (int)st);
        fprintf(stderr, "appledec: Apple does not support this stream "
                "(only ELD v1 mono streams are tested; ELD v2 LD-MPS is rejected)\n");
        AudioComponentInstanceDispose(codec);
        free(file); free(sizes); free(offsets); free(esds_box); return 1;
    }

    /* Output format (rate) and packet frame size. */
    UInt32 cap = 0;
    AudioCodecGetPropertyInfo(codec, kAudioCodecPropertyCurrentOutputFormat, &cap, NULL);
    uint8_t *buf = malloc(cap);
    UInt32 size = cap;
    AudioCodecGetProperty(codec, kAudioCodecPropertyCurrentOutputFormat, &size, buf);
    AudioStreamBasicDescription *out_desc = (AudioStreamBasicDescription *)buf;
    int sample_rate = (int)out_desc->mSampleRate;
    uint32_t out_channels = out_desc->mChannelsPerFrame;
    free(buf);

    cap = 0;
    AudioCodecGetPropertyInfo(codec, kAudioCodecPropertyPacketFrameSize, &cap, NULL);
    buf = malloc(cap);
    size = cap;
    AudioCodecGetProperty(codec, kAudioCodecPropertyPacketFrameSize, &size, buf);
    uint32_t codec_frame = *(uint32_t *)buf;
    free(buf);
    (void)codec_frame;

    /* Decode. */
    size_t max_frames = (size_t)count * frame_length;
    float *out = malloc(max_frames * (size_t)out_channels * sizeof(float));
    if (!out) { fprintf(stderr, "out of memory\n"); AudioComponentInstanceDispose(codec); free(file); free(sizes); free(offsets); free(esds_box); return 1; }
    size_t total_frames = 0;

    for (uint32_t i = 0; i < count; i++) {
        AudioStreamPacketDescription d = {0};
        d.mStartOffset = 0;
        d.mVariableFramesInPacket = 0;
        d.mDataByteSize = sizes[i];

        UInt32 data_size = sizes[i];
        UInt32 num_packets = 1;
        st = AudioCodecAppendInputData(codec, mdat + offsets[i], &data_size, &num_packets, &d);
        if (st != noErr) {
            fprintf(stderr, "sample %u (%u bytes): append st=%d\n", i, sizes[i], (int)st);
            continue;
        }

        UInt32 out_len = (UInt32)(frame_length * (size_t)out_channels * 4);
        UInt32 num_out = 1;
        UInt32 status = 0;
        st = AudioCodecProduceOutputPackets(codec, out + total_frames * (size_t)out_channels, &out_len, &num_out, NULL, &status);
        if (st != noErr) {
            fprintf(stderr, "sample %u: produce st=%d\n", i, (int)st);
            continue;
        }
        total_frames += (size_t)out_len / ((size_t)out_channels * 4);
    }

    /* EOF drain */
    UInt32 zero = 0;
    UInt32 zero_packets = 0;
    st = AudioCodecAppendInputData(codec, mdat, &zero, &zero_packets, NULL);
    for (int i = 0; i < 8; i++) {
        UInt32 out_len = (UInt32)(frame_length * (size_t)out_channels * 4);
        UInt32 num_out = 1;
        UInt32 status = 0;
        st = AudioCodecProduceOutputPackets(codec, out + total_frames * (size_t)out_channels, &out_len, &num_out, NULL, &status);
        total_frames += (size_t)out_len / ((size_t)out_channels * 4);
        if (out_len == 0) break;
        if (status == kAudioCodecProduceOutputPacketAtEOF) break;
    }

    double sum = 0.0, minv = 1e9, maxv = -1e9;
    for (size_t i = 0; i < total_frames * (size_t)out_channels; i++) {
        double v = out[i];
        sum += v * v;
        if (v < minv) minv = v;
        if (v > maxv) maxv = v;
    }
    double rms = total_frames ? sqrt(sum / (total_frames * (size_t)out_channels)) : 0.0;

    printf("appledec: subtype=%s rate=%d ch=%u frames=%zu raw_frames=%zu RMS=%.6f min=%.6f max=%.6f\n",
           subs[matched].name, sample_rate, out_channels, total_frames, total_frames, rms, minv, maxv);

    write_wav(argv[2], out, total_frames, sample_rate, (int)out_channels);
    printf("wrote %s (%zu frames, rate=%d, ch=%u)\n", argv[2], total_frames, sample_rate, out_channels);

    AudioComponentInstanceDispose(codec);
    free(file); free(sizes); free(offsets); free(esds_box); free(out);
    return 0;
}
