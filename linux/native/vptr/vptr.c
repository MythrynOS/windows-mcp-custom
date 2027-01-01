#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>
#include "wlr-virtual-pointer-unstable-v1-client-protocol.h"

static struct wl_display *display;
static struct wl_registry *registry;
static struct zwlr_virtual_pointer_manager_v1 *manager;
static struct wl_seat *seat;
static struct wl_output *output;
static uint32_t manager_version = 0;

static void global_handler(void *data, struct wl_registry *reg, uint32_t name,
                           const char *interface, uint32_t version) {
    (void)data; (void)reg;
    if (strcmp(interface, zwlr_virtual_pointer_manager_v1_interface.name) == 0) {
        manager_version = version < 2 ? version : 2;
        manager = wl_registry_bind(reg, name, &zwlr_virtual_pointer_manager_v1_interface, manager_version);
    } else if (strcmp(interface, wl_seat_interface.name) == 0 && !seat) {
        seat = wl_registry_bind(reg, name, &wl_seat_interface, version < 1 ? version : 1);
    }
}
static void global_remove_handler(void *data, struct wl_registry *reg, uint32_t name) {
    (void)data; (void)reg; (void)name;
}
static const struct wl_registry_listener registry_listener = {
    .global = global_handler,
    .global_remove = global_remove_handler,
};

static uint32_t now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint32_t)(ts.tv_sec * 1000u + ts.tv_nsec / 1000000u);
}

static struct zwlr_virtual_pointer_v1 *make_pointer(void) {
    display = wl_display_connect(NULL);
    if (!display) { fprintf(stderr, "wayland connect failed\n"); exit(2); }
    registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    wl_display_roundtrip(display);
    if (!manager) { fprintf(stderr, "zwlr_virtual_pointer_manager_v1 not advertised\n"); exit(3); }
    struct zwlr_virtual_pointer_v1 *ptr;
    if (manager_version >= 2) {
        ptr = zwlr_virtual_pointer_manager_v1_create_virtual_pointer_with_output(manager, seat, output);
    } else {
        ptr = zwlr_virtual_pointer_manager_v1_create_virtual_pointer(manager, seat);
    }
    wl_display_roundtrip(display);
    return ptr;
}

static void finish(struct zwlr_virtual_pointer_v1 *ptr) {
    zwlr_virtual_pointer_v1_destroy(ptr);
    zwlr_virtual_pointer_manager_v1_destroy(manager);
    if (seat) wl_seat_destroy(seat);
    wl_display_roundtrip(display);
    wl_display_disconnect(display);
}

static void sleep_ms(int ms) {
    if (ms > 0) usleep((useconds_t)ms * 1000u);
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: vptr move DX DY | abs X Y W H | click BUTTON [HOLD_MS] | button BUTTON STATE | scroll DY DX | drag DX DY STEPS MS BUTTON\n");
        return 1;
    }
    const char *cmd = argv[1];
    if (strcmp(cmd, "move") == 0 && argc >= 4) {
        int dx = atoi(argv[2]), dy = atoi(argv[3]);
        struct zwlr_virtual_pointer_v1 *ptr = make_pointer();
        zwlr_virtual_pointer_v1_motion(ptr, now_ms(), wl_fixed_from_double(dx), wl_fixed_from_double(dy));
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        finish(ptr);
    } else if (strcmp(cmd, "abs") == 0 && argc >= 6) {
        int x = atoi(argv[2]), y = atoi(argv[3]), w = atoi(argv[4]), h = atoi(argv[5]);
        struct zwlr_virtual_pointer_v1 *ptr = make_pointer();
        zwlr_virtual_pointer_v1_motion_absolute(ptr, now_ms(), (uint32_t)x, (uint32_t)y, (uint32_t)w, (uint32_t)h);
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        finish(ptr);
    } else if (strcmp(cmd, "click") == 0 && argc >= 3) {
        uint32_t b = (uint32_t)strtoul(argv[2], NULL, 0);
        int hold_ms = argc >= 4 ? atoi(argv[3]) : 50;
        if (hold_ms < 0) hold_ms = 0;
        struct zwlr_virtual_pointer_v1 *ptr = make_pointer();
        zwlr_virtual_pointer_v1_button(ptr, now_ms(), b, WL_POINTER_BUTTON_STATE_PRESSED);
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        sleep_ms(hold_ms);
        zwlr_virtual_pointer_v1_button(ptr, now_ms(), b, WL_POINTER_BUTTON_STATE_RELEASED);
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        finish(ptr);
    } else if (strcmp(cmd, "button") == 0 && argc >= 4) {
        uint32_t b = (uint32_t)strtoul(argv[2], NULL, 0);
        uint32_t st = (uint32_t)strtoul(argv[3], NULL, 0);
        struct zwlr_virtual_pointer_v1 *ptr = make_pointer();
        zwlr_virtual_pointer_v1_button(ptr, now_ms(), b, st);
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        finish(ptr);
    } else if (strcmp(cmd, "scroll") == 0 && argc >= 4) {
        int dy = atoi(argv[2]), dx = atoi(argv[3]);
        struct zwlr_virtual_pointer_v1 *ptr = make_pointer();
        if (dy) {
            zwlr_virtual_pointer_v1_axis_source(ptr, WL_POINTER_AXIS_SOURCE_WHEEL);
            zwlr_virtual_pointer_v1_axis_discrete(ptr, now_ms(), WL_POINTER_AXIS_VERTICAL_SCROLL,
                                                  wl_fixed_from_double((double)(dy > 0 ? 15 : -15) * abs(dy)),
                                                  dy > 0 ? abs(dy) : -abs(dy));
        }
        if (dx) {
            zwlr_virtual_pointer_v1_axis_source(ptr, WL_POINTER_AXIS_SOURCE_WHEEL);
            zwlr_virtual_pointer_v1_axis_discrete(ptr, now_ms(), WL_POINTER_AXIS_HORIZONTAL_SCROLL,
                                                  wl_fixed_from_double((double)(dx > 0 ? 15 : -15) * abs(dx)),
                                                  dx > 0 ? abs(dx) : -abs(dx));
        }
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        finish(ptr);
    } else if (strcmp(cmd, "drag") == 0 && argc >= 7) {
        int dx = atoi(argv[2]), dy = atoi(argv[3]), steps = atoi(argv[4]), ms = atoi(argv[5]);
        uint32_t b = (uint32_t)strtoul(argv[6], NULL, 0);
        if (steps < 1) steps = 1;
        struct zwlr_virtual_pointer_v1 *ptr = make_pointer();
        zwlr_virtual_pointer_v1_button(ptr, now_ms(), b, WL_POINTER_BUTTON_STATE_PRESSED);
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        sleep_ms(60);
        for (int i = 1; i <= steps; i++) {
            zwlr_virtual_pointer_v1_motion(ptr, now_ms(), wl_fixed_from_double((double)dx / steps), wl_fixed_from_double((double)dy / steps));
            zwlr_virtual_pointer_v1_frame(ptr);
            wl_display_roundtrip(display);
            sleep_ms(ms / steps);
        }
        sleep_ms(60);
        zwlr_virtual_pointer_v1_button(ptr, now_ms(), b, WL_POINTER_BUTTON_STATE_RELEASED);
        zwlr_virtual_pointer_v1_frame(ptr);
        wl_display_roundtrip(display);
        finish(ptr);
    } else {
        fprintf(stderr, "bad args\n");
        return 1;
    }
    return 0;
}
