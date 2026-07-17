#ifndef COPILOT_REALTIME_RING_H
#define COPILOT_REALTIME_RING_H

#include <stdbool.h>
#include <stdint.h>
#include <CoreAudio/CoreAudioTypes.h>
#include <CoreAudio/AudioHardware.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct AMCRing AMCRing;
typedef struct AMCAudioIOProcHandle AMCAudioIOProcHandle;

enum {
    AMC_RING_FRAME_DISCONTINUITY = 1u << 0,
};

typedef struct {
    uint32_t channel_count;
    uint32_t byte_count;
    uint32_t payload_offset;
} AMCRingPlaneMetadata;

typedef struct {
    uint64_t capture_timestamp_ns;
    AudioStreamBasicDescription format;
    uint32_t plane_count;
    uint32_t payload_byte_count;
    uint32_t flags;
} AMCRingFrameMetadata;

AMCRing *amc_ring_create(
    uint32_t slot_count,
    uint32_t max_planes,
    uint32_t bytes_per_slot,
    uint32_t timebase_numer,
    uint32_t timebase_denom
);

void amc_ring_destroy(AMCRing *ring);

bool amc_ring_push(
    AMCRing *ring,
    const uint8_t *bytes,
    uint32_t length,
    uint64_t capture_timestamp_ns
);

bool amc_ring_push_abl(
    AMCRing *ring,
    const AudioBufferList *buffers,
    const AudioStreamBasicDescription *format,
    uint64_t capture_timestamp_ns
);

bool amc_ring_pop(
    AMCRing *ring,
    AMCRingFrameMetadata *metadata,
    AMCRingPlaneMetadata *planes,
    uint32_t plane_capacity,
    void *payload,
    uint32_t payload_capacity
);

void amc_ring_set_format(AMCRing *ring, const AudioStreamBasicDescription *format);
void amc_ring_discard_pending(AMCRing *ring);
void amc_ring_clear(AMCRing *ring);
void amc_ring_mark_discontinuity(AMCRing *ring);
uint64_t amc_ring_drop_count(const AMCRing *ring);
uint64_t amc_ring_dropped(const AMCRing *ring);
uint32_t amc_ring_max_planes(const AMCRing *ring);
uint32_t amc_ring_bytes_per_slot(const AMCRing *ring);

OSStatus amc_ring_io_proc(
    AudioObjectID device,
    const AudioTimeStamp *now,
    const AudioBufferList *input_data,
    const AudioTimeStamp *input_time,
    AudioBufferList *output_data,
    const AudioTimeStamp *output_time,
    void *client_data
);

AMCAudioIOProcHandle *amc_ring_io_proc_create(
    AudioObjectID device,
    AMCRing *ring,
    OSStatus *status
);
OSStatus amc_ring_io_proc_start(AMCAudioIOProcHandle *handle);
OSStatus amc_ring_io_proc_stop(AMCAudioIOProcHandle *handle);
OSStatus amc_ring_io_proc_destroy(AMCAudioIOProcHandle *handle);

#ifdef __cplusplus
}
#endif

#endif
