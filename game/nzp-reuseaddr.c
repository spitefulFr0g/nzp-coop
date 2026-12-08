/* LD_PRELOAD shim for the pinned NZP FTE server.
 *
 * On restart/changelevel FTE closes and rebinds its TCP listener. For a
 * specific address (127.0.0.1) it binds without SO_REUSEADDR, so the bind
 * fails with EADDRINUSE while any accepted player connection still holds the
 * port, leaving the server with no listener. Setting SO_REUSEADDR on every
 * IPv4/IPv6 stream socket before bind lets the rebind succeed (accepted
 * sockets inherit it from the listener). Linux still refuses a second
 * listener on the same address, so this cannot be used to steal the port.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <sys/socket.h>

int bind(int fd, const struct sockaddr *addr, socklen_t len)
{
    static int (*real_bind)(int, const struct sockaddr *, socklen_t);
    if (!real_bind)
        real_bind = (int (*)(int, const struct sockaddr *, socklen_t))dlsym(RTLD_NEXT, "bind");
    if (addr && (addr->sa_family == AF_INET || addr->sa_family == AF_INET6)) {
        int type = 0, one = 1;
        socklen_t tlen = sizeof(type);
        if (getsockopt(fd, SOL_SOCKET, SO_TYPE, &type, &tlen) == 0 && type == SOCK_STREAM)
            setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
    }
    return real_bind(fd, addr, len);
}
