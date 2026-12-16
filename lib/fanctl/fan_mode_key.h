#ifndef TTYTOOLS_FAN_MODE_KEY_H
#define TTYTOOLS_FAN_MODE_KEY_H

#include <stdbool.h>
#include <stdio.h>
#include <string.h>

/* Probe the firmware spellings in order. SMC keys are case-sensitive:
 * Apple Silicon may expose F<N>md, while other models expose F<N>Md. */
typedef bool (*fan_mode_key_probe_fn)(const char *key, void *context);

static inline bool fan_mode_key_select(int index,
                                       fan_mode_key_probe_fn probe,
                                       void *context,
                                       char selected[5]) {
    char candidate[5];

    if (!probe || !selected) return false;

    snprintf(candidate, sizeof(candidate), "F%dmd", index);
    if (probe(candidate, context)) {
        memcpy(selected, candidate, sizeof(candidate));
        return true;
    }

    snprintf(candidate, sizeof(candidate), "F%dMd", index);
    if (probe(candidate, context)) {
        memcpy(selected, candidate, sizeof(candidate));
        return true;
    }

    selected[0] = '\0';
    return false;
}

#endif
