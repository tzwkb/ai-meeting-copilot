#include <algorithm>
#include <cstdint>
#include <cstring>
#include <string>
#include <vector>

#include "whisper.h"

extern "C" void *amc_whisper_create(const char *model_path, int) {
    whisper_context_params context_params = whisper_context_default_params();
    context_params.flash_attn = true;
    return whisper_init_from_file_with_params(model_path, context_params);
}

extern "C" int amc_whisper_transcribe_pcm_s16le(
    void *opaque,
    const int16_t *samples,
    size_t sample_count,
    const char *initial_prompt,
    char *text,
    size_t text_capacity,
    float *confidence
) {
    if (!opaque || !samples || !text || text_capacity == 0 || !confidence) return 1;
    auto *context = static_cast<whisper_context *>(opaque);
    std::vector<float> pcm(sample_count);
    std::transform(samples, samples + sample_count, pcm.begin(), [](int16_t value) {
        return static_cast<float>(value) / 32768.0f;
    });
    whisper_full_params params = whisper_full_default_params(WHISPER_SAMPLING_BEAM_SEARCH);
    params.beam_search.beam_size = 5;
    params.language = "auto";
    params.initial_prompt =
        initial_prompt && initial_prompt[0] ? initial_prompt : nullptr;
    params.translate = false;
    params.no_context = true;
    params.no_timestamps = true;
    params.single_segment = true;
    params.print_progress = false;
    params.print_realtime = false;
    params.print_timestamps = false;
    if (whisper_full(context, params, pcm.data(), static_cast<int>(pcm.size())) != 0) return 2;
    std::string transcript;
    double probability = 0.0;
    int token_count = 0;
    const int segments = whisper_full_n_segments(context);
    for (int segment = 0; segment < segments; ++segment) {
        transcript += whisper_full_get_segment_text(context, segment);
        const int tokens = whisper_full_n_tokens(context, segment);
        for (int token = 0; token < tokens; ++token) {
            probability += whisper_full_get_token_p(context, segment, token);
            ++token_count;
        }
    }
    if (transcript.size() + 1 > text_capacity) return 3;
    std::memcpy(text, transcript.c_str(), transcript.size() + 1);
    *confidence = token_count ? static_cast<float>(probability / token_count) : 0.0f;
    return 0;
}

extern "C" void amc_whisper_reset(void *) {}

extern "C" void amc_whisper_destroy(void *opaque) {
    if (opaque) whisper_free(static_cast<whisper_context *>(opaque));
}
