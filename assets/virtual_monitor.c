/* Native Wayland virtual-monitor helper using KWin's zkde_screencast_unstable_v1.
 *
 * Creates a single virtual output inside an already-running KWin Wayland
 * session without touching any physical display or starting a VNC server, prints
 * `READY output=<name> node=<pw_node_id>` on stdout once the new wl_output
 * is announced, and keeps the virtual output alive until SIGTERM/SIGINT or
 * parent death.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/prctl.h>
#include <sys/signalfd.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>

#include "zkde-screencast-unstable-v1-client-protocol.h"

#define STARTUP_TIMEOUT_MS 10000

struct output_entry {
	uint32_t global_name;
	struct wl_output *proxy;
	char name[128];
	char description[256];
	bool pre_existing;
	bool done;
	struct output_entry *next;
};

struct app_state {
	struct wl_display *display;
	struct wl_registry *registry;
	struct zkde_screencast_unstable_v1 *screencast;
	uint32_t screencast_version;
	struct zkde_screencast_stream_unstable_v1 *stream;

	const char *req_name;
	const char *req_desc;

	struct output_entry *outputs;
	bool marking_complete;

	bool stream_created;
	bool has_serial;
	bool stream_closed;
	bool stream_failed;
	uint32_t pw_node_id;
};

static uint64_t monotonic_ms(void) {
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000L);
}

static void copy_str(char *dst, size_t dst_sz, const char *src) {
	if (dst_sz == 0) {
		return;
	}
	if (src == NULL) {
		dst[0] = '\0';
		return;
	}
	snprintf(dst, dst_sz, "%s", src);
}

static void output_handle_geometry(void *data, struct wl_output *wl_output,
				   int32_t x, int32_t y, int32_t physical_width,
				   int32_t physical_height, int32_t subpixel,
				   const char *make, const char *model,
				   int32_t transform) {
	(void)data;
	(void)wl_output;
	(void)x;
	(void)y;
	(void)physical_width;
	(void)physical_height;
	(void)subpixel;
	(void)make;
	(void)model;
	(void)transform;
}

static void output_handle_mode(void *data, struct wl_output *wl_output,
			       uint32_t flags, int32_t width, int32_t height,
			       int32_t refresh) {
	(void)data;
	(void)wl_output;
	(void)flags;
	(void)width;
	(void)height;
	(void)refresh;
}

static void output_handle_done(void *data, struct wl_output *wl_output) {
	(void)wl_output;
	struct output_entry *entry = (struct output_entry *)data;
	entry->done = true;
}

static void output_handle_scale(void *data, struct wl_output *wl_output,
				int32_t factor) {
	(void)data;
	(void)wl_output;
	(void)factor;
}

static void output_handle_name(void *data, struct wl_output *wl_output,
			       const char *name) {
	(void)wl_output;
	struct output_entry *entry = (struct output_entry *)data;
	copy_str(entry->name, sizeof(entry->name), name);
}

static void output_handle_description(void *data, struct wl_output *wl_output,
				      const char *description) {
	(void)wl_output;
	struct output_entry *entry = (struct output_entry *)data;
	copy_str(entry->description, sizeof(entry->description), description);
}

static const struct wl_output_listener output_listener = {
	.geometry = output_handle_geometry,
	.mode = output_handle_mode,
	.done = output_handle_done,
	.scale = output_handle_scale,
	.name = output_handle_name,
	.description = output_handle_description,
};

static void registry_handle_global(void *data, struct wl_registry *registry,
				   uint32_t name, const char *interface,
				   uint32_t version) {
	struct app_state *state = (struct app_state *)data;
	if (strcmp(interface, zkde_screencast_unstable_v1_interface.name) == 0) {
		uint32_t bind_ver = version < 6 ? version : 6;
		if (bind_ver >= 2 && state->screencast == NULL) {
			state->screencast = (struct zkde_screencast_unstable_v1 *)
				wl_registry_bind(
					registry, name,
					&zkde_screencast_unstable_v1_interface,
					bind_ver);
			state->screencast_version = bind_ver;
		}
		return;
	}
	if (strcmp(interface, wl_output_interface.name) == 0) {
		uint32_t bind_ver = version < 4 ? version : 4;
		struct output_entry *entry =
			(struct output_entry *)calloc(1, sizeof(*entry));
		if (entry == NULL) {
			return;
		}
		entry->global_name = name;
		entry->pre_existing = false;
		entry->proxy = (struct wl_output *)wl_registry_bind(
			registry, name, &wl_output_interface, bind_ver);
		if (entry->proxy == NULL) {
			free(entry);
			return;
		}
		wl_output_add_listener(entry->proxy, &output_listener, entry);
		entry->next = state->outputs;
		state->outputs = entry;
	}
}

static void registry_handle_global_remove(void *data,
					  struct wl_registry *registry,
					  uint32_t name) {
	(void)registry;
	struct app_state *state = (struct app_state *)data;
	struct output_entry **link = &state->outputs;
	while (*link != NULL) {
		struct output_entry *cur = *link;
		if (cur->global_name == name) {
			*link = cur->next;
			if (cur->proxy != NULL) {
				wl_output_destroy(cur->proxy);
			}
			free(cur);
			return;
		}
		link = &cur->next;
	}
}

static const struct wl_registry_listener registry_listener = {
	.global = registry_handle_global,
	.global_remove = registry_handle_global_remove,
};

static void stream_handle_closed(void *data,
				 struct zkde_screencast_stream_unstable_v1 *stream) {
	(void)stream;
	struct app_state *state = (struct app_state *)data;
	state->stream_closed = true;
}

static void stream_handle_created(void *data,
				  struct zkde_screencast_stream_unstable_v1 *stream,
				  uint32_t node) {
	(void)stream;
	struct app_state *state = (struct app_state *)data;
	state->pw_node_id = node;
	state->stream_created = true;
}

static void stream_handle_failed(void *data,
				 struct zkde_screencast_stream_unstable_v1 *stream,
				 const char *error) {
	(void)stream;
	struct app_state *state = (struct app_state *)data;
	fprintf(stderr, "clippon-virtual-monitor: screencast failed: %s\n",
		error != NULL ? error : "unknown error");
	state->stream_failed = true;
}

static void stream_handle_serial(void *data,
				 struct zkde_screencast_stream_unstable_v1 *stream,
				 uint32_t object_serial_hi,
				 uint32_t object_serial_low) {
	(void)stream;
	(void)object_serial_hi;
	(void)object_serial_low;
	struct app_state *state = (struct app_state *)data;
	state->has_serial = true;
}

static const struct zkde_screencast_stream_unstable_v1_listener stream_listener = {
	.closed = stream_handle_closed,
	.created = stream_handle_created,
	.failed = stream_handle_failed,
	.serial = stream_handle_serial,
};

static struct output_entry *find_ready_virtual_output(struct app_state *state) {
	struct output_entry *fallback = NULL;
	for (struct output_entry *e = state->outputs; e != NULL; e = e->next) {
		if (e->pre_existing || !e->done || e->name[0] == '\0') {
			continue;
		}
		if (state->req_name != NULL && state->req_name[0] != '\0' &&
		    strstr(e->name, state->req_name) != NULL) {
			return e;
		}
		if (state->req_desc != NULL && state->req_desc[0] != '\0' &&
		    strcmp(e->description, state->req_desc) == 0) {
			return e;
		}
		if (fallback == NULL) {
			fallback = e;
		}
	}
	return fallback;
}

static int dispatch_wayland_once(struct wl_display *display, int sfd,
				 int timeout_ms, bool *signaled) {
	while (wl_display_prepare_read(display) != 0) {
		if (wl_display_dispatch_pending(display) < 0) {
			return -1;
		}
	}
	if (wl_display_flush(display) < 0 && errno != EAGAIN) {
		wl_display_cancel_read(display);
		return -1;
	}

	struct pollfd fds[2];
	fds[0].fd = wl_display_get_fd(display);
	fds[0].events = POLLIN;
	fds[0].revents = 0;
	fds[1].fd = sfd;
	fds[1].events = POLLIN;
	fds[1].revents = 0;

	int rc;
	do {
		rc = poll(fds, 2, timeout_ms);
	} while (rc < 0 && errno == EINTR);

	if (rc < 0) {
		wl_display_cancel_read(display);
		return -1;
	}
	if (rc == 0) {
		wl_display_cancel_read(display);
		return 0;
	}

	if (fds[1].revents & POLLIN) {
		struct signalfd_siginfo info;
		ssize_t n = read(sfd, &info, sizeof(info));
		(void)n;
		*signaled = true;
		wl_display_cancel_read(display);
		return 1;
	}

	if (fds[0].revents & (POLLERR | POLLHUP | POLLNVAL)) {
		wl_display_cancel_read(display);
		return -1;
	}

	if (fds[0].revents & POLLIN) {
		if (wl_display_read_events(display) < 0) {
			return -1;
		}
		if (wl_display_dispatch_pending(display) < 0) {
			return -1;
		}
	} else {
		wl_display_cancel_read(display);
	}
	return 1;
}

static void cleanup_state(struct app_state *state) {
	if (state->stream != NULL) {
		zkde_screencast_stream_unstable_v1_close(state->stream);
		state->stream = NULL;
		if (state->display != NULL) {
			wl_display_roundtrip(state->display);
		}
	}
	if (state->screencast != NULL) {
		zkde_screencast_unstable_v1_destroy(state->screencast);
		state->screencast = NULL;
	}
	struct output_entry *cur = state->outputs;
	while (cur != NULL) {
		struct output_entry *next = cur->next;
		if (cur->proxy != NULL) {
			wl_output_destroy(cur->proxy);
		}
		free(cur);
		cur = next;
	}
	state->outputs = NULL;
	if (state->registry != NULL) {
		wl_registry_destroy(state->registry);
		state->registry = NULL;
	}
	if (state->display != NULL) {
		wl_display_disconnect(state->display);
		state->display = NULL;
	}
}

static void usage(FILE *out) {
	fprintf(out,
		"Usage: clippon-virtual-monitor --width W --height H "
		"[--scale S] [--name NAME] [--description DESC]\n");
}

int main(int argc, char **argv) {
	int width = 0;
	int height = 0;
	double scale = 1.0;
	const char *name = "clippon";
	const char *description = "Clippon Virtual Desktop";

	for (int i = 1; i < argc; i++) {
		if (strcmp(argv[i], "--width") == 0 && i + 1 < argc) {
			width = atoi(argv[++i]);
		} else if (strcmp(argv[i], "--height") == 0 && i + 1 < argc) {
			height = atoi(argv[++i]);
		} else if (strcmp(argv[i], "--scale") == 0 && i + 1 < argc) {
			scale = atof(argv[++i]);
		} else if (strcmp(argv[i], "--name") == 0 && i + 1 < argc) {
			name = argv[++i];
		} else if (strcmp(argv[i], "--description") == 0 && i + 1 < argc) {
			description = argv[++i];
		} else if (strcmp(argv[i], "-h") == 0 ||
			   strcmp(argv[i], "--help") == 0) {
			usage(stdout);
			return 0;
		} else {
			fprintf(stderr, "clippon-virtual-monitor: unknown option %s\n",
				argv[i]);
			usage(stderr);
			return 2;
		}
	}

	if (width <= 0 || height <= 0 || scale <= 0.0) {
		fprintf(stderr,
			"clippon-virtual-monitor: --width, --height (> 0) are required and --scale must be > 0\n");
		usage(stderr);
		return 2;
	}

	pid_t parent = getppid();
	if (prctl(PR_SET_PDEATHSIG, SIGTERM) == 0) {
		if (getppid() != parent) {
			return 0;
		}
	}

	sigset_t mask;
	sigemptyset(&mask);
	sigaddset(&mask, SIGINT);
	sigaddset(&mask, SIGTERM);
	if (sigprocmask(SIG_BLOCK, &mask, NULL) < 0) {
		perror("clippon-virtual-monitor: sigprocmask");
		return 1;
	}
	int sfd = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
	if (sfd < 0) {
		perror("clippon-virtual-monitor: signalfd");
		return 1;
	}

	struct app_state state;
	memset(&state, 0, sizeof(state));
	state.req_name = name;
	state.req_desc = description;

	state.display = wl_display_connect(NULL);
	if (state.display == NULL) {
		fprintf(stderr,
			"clippon-virtual-monitor: cannot connect to Wayland display\n");
		close(sfd);
		return 1;
	}

	state.registry = wl_display_get_registry(state.display);
	if (state.registry == NULL) {
		fprintf(stderr, "clippon-virtual-monitor: cannot get wl_registry\n");
		cleanup_state(&state);
		close(sfd);
		return 1;
	}
	wl_registry_add_listener(state.registry, &registry_listener, &state);

	/* Two roundtrips: first discovers globals, second gets wl_output info. */
	if (wl_display_roundtrip(state.display) < 0 ||
	    wl_display_roundtrip(state.display) < 0) {
		fprintf(stderr,
			"clippon-virtual-monitor: initial Wayland roundtrip failed\n");
		cleanup_state(&state);
		close(sfd);
		return 1;
	}

	for (struct output_entry *e = state.outputs; e != NULL; e = e->next) {
		e->pre_existing = true;
	}

	if (state.screencast == NULL) {
		fprintf(stderr,
			"clippon-virtual-monitor: zkde_screencast_unstable_v1 (>= v2) "
			"not advertised by KWin; check the KWin permission .desktop file "
			"(X-KDE-Wayland-Interfaces=zkde_screencast_unstable_v1)\n");
		cleanup_state(&state);
		close(sfd);
		return 1;
	}

	wl_fixed_t fixed_scale = wl_fixed_from_double(scale);
	if (state.screencast_version >= 4) {
		state.stream = zkde_screencast_unstable_v1_stream_virtual_output_with_description(
			state.screencast, name, description, width, height,
			fixed_scale, ZKDE_SCREENCAST_UNSTABLE_V1_POINTER_HIDDEN);
	} else {
		state.stream = zkde_screencast_unstable_v1_stream_virtual_output(
			state.screencast, name, width, height,
			fixed_scale, ZKDE_SCREENCAST_UNSTABLE_V1_POINTER_HIDDEN);
	}
	if (state.stream == NULL) {
		fprintf(stderr,
			"clippon-virtual-monitor: failed to create virtual output stream\n");
		cleanup_state(&state);
		close(sfd);
		return 1;
	}
	zkde_screencast_stream_unstable_v1_add_listener(
		state.stream, &stream_listener, &state);

	uint64_t deadline = monotonic_ms() + STARTUP_TIMEOUT_MS;
	bool signaled = false;
	bool ready_printed = false;
	int exit_code = 0;

	while (!signaled && !state.stream_closed && !state.stream_failed) {
		if (!ready_printed) {
			struct output_entry *virt = find_ready_virtual_output(&state);
			if ((state.stream_created || state.has_serial) && virt != NULL) {
				printf("READY output=%s node=%u\n",
				       virt->name, state.pw_node_id);
				fflush(stdout);
				ready_printed = true;
			}
		}

		int timeout_ms = -1;
		if (!ready_printed) {
			uint64_t now = monotonic_ms();
			if (now >= deadline) {
				fprintf(stderr,
					"clippon-virtual-monitor: timed out waiting for virtual output\n");
				exit_code = 1;
				break;
			}
			uint64_t rem = deadline - now;
			timeout_ms = rem > 500 ? 500 : (int)rem;
		}

		int rc = dispatch_wayland_once(state.display, sfd, timeout_ms, &signaled);
		if (rc < 0) {
			fprintf(stderr,
				"clippon-virtual-monitor: Wayland display connection error\n");
			exit_code = 1;
			break;
		}
	}

	if (state.stream_failed || (state.stream_closed && !signaled)) {
		exit_code = 1;
	}

	cleanup_state(&state);
	close(sfd);
	return exit_code;
}
