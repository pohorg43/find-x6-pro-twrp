#include <arpa/inet.h>
#include <errno.h>
#include <net/route.h>
#include <netinet/in.h>
#include <stdio.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <unistd.h>

static void fill_addr(struct sockaddr* sa, in_addr_t addr) {
    struct sockaddr_in* sin = (struct sockaddr_in*)sa;
    memset(sin, 0, sizeof(*sin));
    sin->sin_family = AF_INET;
    sin->sin_addr.s_addr = addr;
}

int main(int argc, char** argv) {
    if (argc != 3) {
        fprintf(stderr, "Usage: %s <iface> <gateway_ipv4>\n", argv[0]);
        return 2;
    }

    struct in_addr gw;
    if (inet_pton(AF_INET, argv[2], &gw) != 1) {
        fprintf(stderr, "set_default_gw: invalid IPv4 gateway: %s\n", argv[2]);
        return 2;
    }

    int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd < 0) {
        perror("set_default_gw: socket");
        return 1;
    }

    struct rtentry rt;
    memset(&rt, 0, sizeof(rt));
    fill_addr(&rt.rt_dst, INADDR_ANY);
    fill_addr(&rt.rt_genmask, INADDR_ANY);
    rt.rt_dev = argv[1];
    rt.rt_flags = RTF_UP;

    // Best-effort clear any stale default route on this interface first.
    (void)ioctl(fd, SIOCDELRT, &rt);

    memset(&rt, 0, sizeof(rt));
    fill_addr(&rt.rt_dst, INADDR_ANY);
    fill_addr(&rt.rt_genmask, INADDR_ANY);
    fill_addr(&rt.rt_gateway, gw.s_addr);
    rt.rt_dev = argv[1];
    rt.rt_flags = RTF_UP | RTF_GATEWAY;

    if (ioctl(fd, SIOCADDRT, &rt) != 0 && errno != EEXIST) {
        perror("set_default_gw: SIOCADDRT");
        close(fd);
        return 1;
    }

    close(fd);
    return 0;
}
