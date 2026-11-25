#include <inttypes.h>
#include <stdio.h>

#include "tower.h"

static int print_state(tower_handle_t tower)
{
    tower_snapshot_t state;
    if (tower_read(tower, &state) != TOWER_OK) return 0;
    printf("%" PRIu32 " %" PRIu32 " %" PRIu32 " %" PRIu32 " %" PRIu32
           " %" PRIu32 " %" PRIu32 " %" PRIu32 " %" PRIu32 " %" PRIu32 "\n",
           state.floor + 1, state.x, state.y, state.hp, state.attack,
           state.defence, state.gold, state.keys[0], state.keys[1], state.keys[2]);
    return 1;
}

int main(void)
{
    tower_handle_t tower;
    int dx, dy, fields;
    unsigned step = 0;
    int result = 0;
    if (tower_create(NULL, &tower) != TOWER_OK) return 1;
    if (!print_state(tower)) result = 1;

    while (!result && (fields = scanf("%d %d", &dx, &dy)) != EOF) {
        if (fields != 2) {
            result = 1;
            break;
        }
        ++step;
        tower_status_t status = tower_move(tower, dx, dy);
        if (status == TOWER_STATUS_CONFIRM) status = tower_confirm(tower);
        switch (status) {
        case TOWER_STATUS_MOVED:
        case TOWER_STATUS_ITEM:
        case TOWER_STATUS_DOOR:
        case TOWER_STATUS_VICTORY:
        case TOWER_STATUS_STAIRS:
        case TOWER_STATUS_TALK:
            if (!print_state(tower)) result = 1;
            break;
        default:
            fprintf(stderr, "Step %u rejected by Mosaico (status %d)\n", step, status);
            result = 1;
        }
    }

    tower_delete(tower);
    return result;
}
