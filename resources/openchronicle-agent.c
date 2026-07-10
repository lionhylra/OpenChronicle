// A stable TCC identity for the OpenChronicle daemon.
//
// macOS attributes Accessibility and Screen Recording grants to a process
// tree's *responsible process*, which children inherit. Under launchd that is
// the job's own executable, so the daemon's grant lands on whatever binary
// launchd execs.
//
// That binary used to be Python, and Python is a bad place to hold a grant.
// A framework build re-execs itself into
// <prefix>/<version>/.../Resources/Python.app/Contents/MacOS/Python, which is
// ad-hoc signed, so TCC pins the grant to both a versioned path and a cdhash.
// Any interpreter upgrade silently voids it and the daemon keeps running
// blind: screenshots still land, but every capture is missing its
// accessibility tree.
//
// This launcher sits at the top of the tree instead. Grant it once and Python
// underneath becomes freely upgradeable.
//
// It must spawn the daemon as a child and stay alive for the daemon's
// lifetime. Exec'ing would replace this image with Python's and hand the TCC
// identity straight back to Python.app, which is the bug this exists to fix.

#include <errno.h>
#include <limits.h>
#include <mach-o/dyld.h>
#include <signal.h>
#include <spawn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

static volatile pid_t child = 0;

static void forward(int sig) {
    if (child > 0) kill(child, sig);
}

// <root>/OpenChronicle.app/Contents/MacOS/openchronicle-agent -> <root>
static int install_root(char *out, size_t len) {
    char exe[PATH_MAX];
    uint32_t size = sizeof exe;
    if (_NSGetExecutablePath(exe, &size) != 0) return -1;

    char resolved[PATH_MAX];
    if (realpath(exe, resolved) == NULL) return -1;

    for (int i = 0; i < 4; i++) {
        char *slash = strrchr(resolved, '/');
        if (slash == NULL) return -1;
        *slash = '\0';
    }
    if (resolved[0] == '\0') return -1;
    return (size_t)snprintf(out, len, "%s", resolved) < len ? 0 : -1;
}

int main(void) {
    char root[PATH_MAX];
    if (install_root(root, sizeof root) != 0) {
        fprintf(stderr, "openchronicle-agent: cannot locate install root\n");
        return 1;
    }

    char cmd[PATH_MAX];
    if ((size_t)snprintf(cmd, sizeof cmd, "%s/venv/bin/openchronicle", root) >= sizeof cmd) {
        fprintf(stderr, "openchronicle-agent: install path too long\n");
        return 1;
    }

    char *const argv[] = {cmd, "start", "--foreground", NULL};

    // Block until the handlers are armed, so a signal arriving mid-spawn
    // cannot kill us and orphan the daemon.
    sigset_t blocked, prev;
    sigemptyset(&blocked);
    sigaddset(&blocked, SIGTERM);
    sigaddset(&blocked, SIGINT);
    sigprocmask(SIG_BLOCK, &blocked, &prev);

    // The child must not inherit the blocked mask, or `openchronicle stop`
    // would have nothing to deliver SIGTERM to.
    posix_spawnattr_t attr;
    posix_spawnattr_init(&attr);
    posix_spawnattr_setsigmask(&attr, &prev);
    posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETSIGMASK);

    pid_t pid;
    int rc = posix_spawn(&pid, cmd, NULL, &attr, argv, environ);
    posix_spawnattr_destroy(&attr);
    if (rc != 0) {
        fprintf(stderr, "openchronicle-agent: spawn %s: %s\n", cmd, strerror(rc));
        sigprocmask(SIG_SETMASK, &prev, NULL);
        return 1;
    }
    child = pid;

    signal(SIGTERM, forward);
    signal(SIGINT, forward);
    sigprocmask(SIG_SETMASK, &prev, NULL);

    int status;
    while (waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) {
            perror("openchronicle-agent: waitpid");
            return 1;
        }
    }

    if (WIFSIGNALED(status)) return 128 + WTERMSIG(status);
    return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}
