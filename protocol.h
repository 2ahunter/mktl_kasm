#ifndef PROTOCOL_H
#define PROTOCOL_H

#include <stdint.h>
#include <time.h>

#define NUM_CHANNELS 8
#define PROTOCOL_VERSION 2
#define PROTOCOL_END_1 0xDE
#define PROTOCOL_END_2 0xAD
#define ZERO_CODE (1<<15) // Midpoint code for 16-bit command reference

enum {
    CHANNEL_0 = 0,
    CHANNEL_1,
    CHANNEL_2,
    CHANNEL_3,
    CHANNEL_4,
    CHANNEL_5,
    CHANNEL_6,
    CHANNEL_7
};

typedef struct frame {
    uint8_t channel;      // Channel index
    int16_t data;    // Command data 16 bits
} frame_t;

uint8_t version = PROTOCOL_VERSION; // Protocol version


typedef struct command{
    uint8_t version;   // Protocol version
    time_t seconds; // Timestamp
    time_t nanoseconds; // Timestamp
    frame_t frame[NUM_CHANNELS];
    uint8_t end_1;
    uint8_t end_2;
} command_t;


#endif //PROTOCOL_H