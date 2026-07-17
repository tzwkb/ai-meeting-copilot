#include "CopilotRealtimeRing.h"

#include <stdatomic.h>
#include <stdlib.h>
#include <string.h>

_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, "64-bit ring indices must be lock-free");
_Static_assert(ATOMIC_BOOL_LOCK_FREE == 2, "discontinuity flag must be lock-free");

typedef struct {
    AMCRingFrameMetadata metadata;
    AMCRingPlaneMetadata *planes;
    uint8_t *payload;
} AMCRingSlot;

struct AMCRing {
    uint32_t slot_count;
    uint32_t max_planes;
    uint32_t bytes_per_slot;
    uint32_t timebase_numer;
    uint32_t timebase_denom;
    AudioStreamBasicDescription stream_format;
    AMCRingSlot *slots;
    AMCRingPlaneMetadata *all_planes;
    uint8_t *all_payloads;
    _Atomic uint64_t write_index;
    _Atomic uint64_t read_index;
    _Atomic uint64_t drop_count;
    _Atomic bool next_frame_discontinuity;
};

struct AMCAudioIOProcHandle {
    AudioObjectID device;
    AudioDeviceIOProcID io_proc;
};

AMCRing *amc_ring_create(
    uint32_t slot_count,
    uint32_t max_planes,
    uint32_t bytes_per_slot,
    uint32_t timebase_numer,
    uint32_t timebase_denom
) {
    if (slot_count < 2 || max_planes == 0 || bytes_per_slot == 0 ||
        timebase_numer == 0 || timebase_denom == 0) {
        return NULL;
    }
    if ((size_t)slot_count > SIZE_MAX / sizeof(AMCRingSlot) ||
        (size_t)slot_count > SIZE_MAX / max_planes / sizeof(AMCRingPlaneMetadata) ||
        (size_t)slot_count > SIZE_MAX / bytes_per_slot) {
        return NULL;
    }

    AMCRing *ring = calloc(1, sizeof(*ring));
    if (ring == NULL) {
        return NULL;
    }
    ring->slots = calloc(slot_count, sizeof(*ring->slots));
    ring->all_planes = calloc((size_t)slot_count * max_planes, sizeof(*ring->all_planes));
    ring->all_payloads = calloc((size_t)slot_count, bytes_per_slot);
    if (ring->slots == NULL || ring->all_planes == NULL || ring->all_payloads == NULL) {
        amc_ring_destroy(ring);
        return NULL;
    }

    ring->slot_count = slot_count;
    ring->max_planes = max_planes;
    ring->bytes_per_slot = bytes_per_slot;
    ring->timebase_numer = timebase_numer;
    ring->timebase_denom = timebase_denom;
    for (uint32_t index = 0; index < slot_count; index++) {
        ring->slots[index].planes = ring->all_planes + ((size_t)index * max_planes);
        ring->slots[index].payload = ring->all_payloads + ((size_t)index * bytes_per_slot);
    }
    atomic_init(&ring->write_index, 0);
    atomic_init(&ring->read_index, 0);
    atomic_init(&ring->drop_count, 0);
    atomic_init(&ring->next_frame_discontinuity, false);
    return ring;
}

void amc_ring_destroy(AMCRing *ring) {
    if (ring == NULL) {
        return;
    }
    free(ring->all_payloads);
    free(ring->all_planes);
    free(ring->slots);
    free(ring);
}

bool amc_ring_push(
    AMCRing *ring,
    const uint8_t *bytes,
    uint32_t length,
    uint64_t capture_timestamp_ns
) {
    if (ring == NULL || (length > 0 && bytes == NULL) || length > ring->bytes_per_slot) {
        return false;
    }

    uint64_t write_index = atomic_load_explicit(&ring->write_index, memory_order_relaxed);
    uint64_t read_index = atomic_load_explicit(&ring->read_index, memory_order_acquire);
    if (write_index - read_index >= ring->slot_count) {
        uint64_t drop_count = atomic_load_explicit(&ring->drop_count, memory_order_relaxed);
        atomic_store_explicit(&ring->drop_count, drop_count + 1, memory_order_relaxed);
        return false;
    }

    AMCRingSlot *slot = &ring->slots[write_index % ring->slot_count];
    if (length > 0) {
        memcpy(slot->payload, bytes, length);
    }
    slot->planes[0].channel_count = 1;
    slot->planes[0].byte_count = length;
    slot->planes[0].payload_offset = 0;
    slot->metadata.capture_timestamp_ns = capture_timestamp_ns;
    slot->metadata.format = ring->stream_format;
    slot->metadata.plane_count = 1;
    slot->metadata.payload_byte_count = length;
    bool discontinuity = atomic_load_explicit(
        &ring->next_frame_discontinuity,
        memory_order_acquire
    );
    if (discontinuity) {
        atomic_store_explicit(&ring->next_frame_discontinuity, false, memory_order_release);
    }
    slot->metadata.flags = discontinuity ? AMC_RING_FRAME_DISCONTINUITY : 0;
    atomic_store_explicit(&ring->write_index, write_index + 1, memory_order_release);
    return true;
}

bool amc_ring_push_abl(
    AMCRing *ring,
    const AudioBufferList *buffers,
    const AudioStreamBasicDescription *format,
    uint64_t capture_timestamp_ns
) {
    if (ring == NULL || buffers == NULL || format == NULL ||
        buffers->mNumberBuffers == 0 || buffers->mNumberBuffers > ring->max_planes) {
        return false;
    }
    uint32_t payload_bytes = 0;
    for (uint32_t index = 0; index < buffers->mNumberBuffers; index++) {
        const AudioBuffer *buffer = &buffers->mBuffers[index];
        if ((buffer->mDataByteSize > 0 && buffer->mData == NULL) ||
            buffer->mDataByteSize > ring->bytes_per_slot - payload_bytes) {
            return false;
        }
        payload_bytes += buffer->mDataByteSize;
    }

    uint64_t write_index = atomic_load_explicit(&ring->write_index, memory_order_relaxed);
    uint64_t read_index = atomic_load_explicit(&ring->read_index, memory_order_acquire);
    if (write_index - read_index >= ring->slot_count) {
        uint64_t drop_count = atomic_load_explicit(&ring->drop_count, memory_order_relaxed);
        atomic_store_explicit(&ring->drop_count, drop_count + 1, memory_order_relaxed);
        return false;
    }

    AMCRingSlot *slot = &ring->slots[write_index % ring->slot_count];
    uint32_t payload_offset = 0;
    for (uint32_t index = 0; index < buffers->mNumberBuffers; index++) {
        const AudioBuffer *buffer = &buffers->mBuffers[index];
        slot->planes[index].channel_count = buffer->mNumberChannels;
        slot->planes[index].byte_count = buffer->mDataByteSize;
        slot->planes[index].payload_offset = payload_offset;
        if (buffer->mDataByteSize > 0) {
            memcpy(slot->payload + payload_offset, buffer->mData, buffer->mDataByteSize);
        }
        payload_offset += buffer->mDataByteSize;
    }
    slot->metadata.capture_timestamp_ns = capture_timestamp_ns;
    slot->metadata.format = *format;
    slot->metadata.plane_count = buffers->mNumberBuffers;
    slot->metadata.payload_byte_count = payload_bytes;
    bool discontinuity = atomic_load_explicit(
        &ring->next_frame_discontinuity,
        memory_order_acquire
    );
    if (discontinuity) {
        atomic_store_explicit(&ring->next_frame_discontinuity, false, memory_order_release);
    }
    slot->metadata.flags = discontinuity ? AMC_RING_FRAME_DISCONTINUITY : 0;
    atomic_store_explicit(&ring->write_index, write_index + 1, memory_order_release);
    return true;
}

bool amc_ring_pop(
    AMCRing *ring,
    AMCRingFrameMetadata *metadata,
    AMCRingPlaneMetadata *planes,
    uint32_t plane_capacity,
    void *payload,
    uint32_t payload_capacity
) {
    if (ring == NULL || metadata == NULL || planes == NULL || payload == NULL) {
        return false;
    }
    uint64_t read_index = atomic_load_explicit(&ring->read_index, memory_order_relaxed);
    uint64_t write_index = atomic_load_explicit(&ring->write_index, memory_order_acquire);
    if (read_index == write_index) {
        return false;
    }

    const AMCRingSlot *slot = &ring->slots[read_index % ring->slot_count];
    if (plane_capacity < slot->metadata.plane_count ||
        payload_capacity < slot->metadata.payload_byte_count) {
        return false;
    }
    *metadata = slot->metadata;
    memcpy(planes, slot->planes, slot->metadata.plane_count * sizeof(*planes));
    memcpy(payload, slot->payload, slot->metadata.payload_byte_count);
    atomic_store_explicit(&ring->read_index, read_index + 1, memory_order_release);
    return true;
}

void amc_ring_set_format(AMCRing *ring, const AudioStreamBasicDescription *format) {
    if (ring != NULL && format != NULL) {
        ring->stream_format = *format;
    }
}

void amc_ring_discard_pending(AMCRing *ring) {
    if (ring == NULL) {
        return;
    }
    uint64_t write_index = atomic_load_explicit(&ring->write_index, memory_order_acquire);
    atomic_store_explicit(&ring->read_index, write_index, memory_order_release);
}

void amc_ring_clear(AMCRing *ring) {
    amc_ring_discard_pending(ring);
}

void amc_ring_mark_discontinuity(AMCRing *ring) {
    if (ring != NULL) {
        atomic_store_explicit(&ring->next_frame_discontinuity, true, memory_order_release);
    }
}

uint64_t amc_ring_drop_count(const AMCRing *ring) {
    if (ring == NULL) {
        return 0;
    }
    return atomic_load_explicit(&ring->drop_count, memory_order_relaxed);
}

uint64_t amc_ring_dropped(const AMCRing *ring) {
    return amc_ring_drop_count(ring);
}

uint32_t amc_ring_max_planes(const AMCRing *ring) {
    return ring == NULL ? 0 : ring->max_planes;
}

uint32_t amc_ring_bytes_per_slot(const AMCRing *ring) {
    return ring == NULL ? 0 : ring->bytes_per_slot;
}

OSStatus amc_ring_io_proc(
    AudioObjectID device,
    const AudioTimeStamp *now,
    const AudioBufferList *input_data,
    const AudioTimeStamp *input_time,
    AudioBufferList *output_data,
    const AudioTimeStamp *output_time,
    void *client_data
) {
    (void)device;
    (void)now;
    (void)output_data;
    (void)output_time;
    AMCRing *ring = client_data;
    if (ring == NULL || input_data == NULL || input_time == NULL ||
        (input_time->mFlags & kAudioTimeStampHostTimeValid) == 0) {
        return noErr;
    }
    uint64_t low_product = (uint64_t)(uint32_t)input_time->mHostTime * ring->timebase_numer;
    uint64_t high_product = (input_time->mHostTime >> 32) * ring->timebase_numer;
    uint32_t limb0 = (uint32_t)low_product;
    uint64_t middle = (high_product & UINT32_MAX) + (low_product >> 32);
    uint32_t limb1 = (uint32_t)middle;
    uint32_t limb2 = (uint32_t)((high_product >> 32) + (middle >> 32));
    uint64_t remainder = 0;
    uint64_t current = (remainder << 32) | limb2;
    uint32_t quotient2 = (uint32_t)(current / ring->timebase_denom);
    remainder = current % ring->timebase_denom;
    current = (remainder << 32) | limb1;
    uint32_t quotient1 = (uint32_t)(current / ring->timebase_denom);
    remainder = current % ring->timebase_denom;
    current = (remainder << 32) | limb0;
    uint32_t quotient0 = (uint32_t)(current / ring->timebase_denom);
    if (quotient2 != 0) {
        return noErr;
    }
    uint64_t timestamp_ns = ((uint64_t)quotient1 << 32) | quotient0;
    amc_ring_push_abl(ring, input_data, &ring->stream_format, timestamp_ns);
    return noErr;
}

AMCAudioIOProcHandle *amc_ring_io_proc_create(
    AudioObjectID device,
    AMCRing *ring,
    OSStatus *status
) {
    if (status == NULL) {
        return NULL;
    }
    *status = kAudio_ParamError;
    if (ring == NULL) {
        return NULL;
    }
    AMCAudioIOProcHandle *handle = calloc(1, sizeof(*handle));
    if (handle == NULL) {
        *status = kAudioHardwareUnspecifiedError;
        return NULL;
    }
    handle->device = device;
    *status = AudioDeviceCreateIOProcID(
        device,
        amc_ring_io_proc,
        ring,
        &handle->io_proc
    );
    if (*status != noErr || handle->io_proc == NULL) {
        free(handle);
        return NULL;
    }
    return handle;
}

OSStatus amc_ring_io_proc_start(AMCAudioIOProcHandle *handle) {
    if (handle == NULL || handle->io_proc == NULL) {
        return kAudio_ParamError;
    }
    return AudioDeviceStart(handle->device, handle->io_proc);
}

OSStatus amc_ring_io_proc_stop(AMCAudioIOProcHandle *handle) {
    if (handle == NULL || handle->io_proc == NULL) {
        return kAudio_ParamError;
    }
    return AudioDeviceStop(handle->device, handle->io_proc);
}

OSStatus amc_ring_io_proc_destroy(AMCAudioIOProcHandle *handle) {
    if (handle == NULL || handle->io_proc == NULL) {
        return kAudio_ParamError;
    }
    OSStatus status = AudioDeviceDestroyIOProcID(handle->device, handle->io_proc);
    free(handle);
    return status;
}
