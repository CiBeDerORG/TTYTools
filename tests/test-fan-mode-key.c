#include "fan_mode_key.h"

#include <assert.h>
#include <stdio.h>
#include <string.h>

typedef struct {
    const char *available[2];
    int calls;
    char seen[2][5];
} mock_smc_t;

static bool mock_probe(const char *key, void *context) {
    mock_smc_t *mock = (mock_smc_t *)context;
    if (mock->calls < 2)
        snprintf(mock->seen[mock->calls], sizeof(mock->seen[mock->calls]), "%s", key);
    mock->calls++;
    for (int i = 0; i < 2; i++)
        if (mock->available[i] && strcmp(mock->available[i], key) == 0)
            return true;
    return false;
}

int main(void) {
    char selected[5];

    mock_smc_t apple_silicon = { .available = { "F0md", NULL } };
    assert(fan_mode_key_select(0, mock_probe, &apple_silicon, selected));
    assert(strcmp(selected, "F0md") == 0);
    assert(apple_silicon.calls == 1);
    assert(strcmp(apple_silicon.seen[0], "F0md") == 0);

    mock_smc_t uppercase_legacy = { .available = { "F1Md", NULL } };
    assert(fan_mode_key_select(1, mock_probe, &uppercase_legacy, selected));
    assert(strcmp(selected, "F1Md") == 0);
    assert(uppercase_legacy.calls == 2);
    assert(strcmp(uppercase_legacy.seen[0], "F1md") == 0);
    assert(strcmp(uppercase_legacy.seen[1], "F1Md") == 0);

    mock_smc_t both = { .available = { "F2md", "F2Md" } };
    assert(fan_mode_key_select(2, mock_probe, &both, selected));
    assert(strcmp(selected, "F2md") == 0);
    assert(both.calls == 1);

    mock_smc_t neither = { .available = { NULL, NULL } };
    assert(!fan_mode_key_select(3, mock_probe, &neither, selected));
    assert(selected[0] == '\0');
    assert(neither.calls == 2);

    puts("fan mode key detection tests passed.");
    return 0;
}
