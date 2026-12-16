// SPDX-License-Identifier: GPL-2.0-only
/*
 * RPIThread: lets a privileged user-space program send firmware commands ("ioctls") to
 * the Wi-Fi chip over netlink.  The message layout is the one Nexmon's tools use:
 *
 *   struct nlmsghdr, then { "NEX", type = 0, cookie, cmd, set } and the command's buffer.
 *
 * The reply echoes the message with the updated buffer, and `set` holds the result
 * (0 or a negative errno).  Unlike Nexmon's own hook this one requires CAP_NET_ADMIN.
 */
#include <linux/kernel.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/netlink.h>
#include <linux/string.h>
#include <net/net_namespace.h>
#include <net/netlink.h>
#include <net/sock.h>
#include <brcmu_utils.h>
#include <brcmu_wifi.h>
#include "core.h"
#include "bus.h"
#include "fwil.h"
#include "rpithread.h"

#define RPITHREAD_NETLINK	31
#define RPITHREAD_MAX_PAYLOAD	8192

struct rpithread_msg {
	char magic[3];
	u8 type;
	__le32 cookie;
	u32 cmd;
	u32 set;
	u8 payload[];
};

static struct sock *rpithread_sock;
static struct brcmf_if *rpithread_ifp;
static DEFINE_MUTEX(rpithread_lock);	/* protects rpithread_ifp while a command runs */

static void rpithread_input(struct sk_buff *skb)
{
	struct nlmsghdr *nlh = nlmsg_hdr(skb), *rnlh;
	struct rpithread_msg *msg;
	struct sk_buff *reply;
	int len, err;

	if (!nlmsg_ok(nlh, skb->len))
		return;
	len = nlmsg_len(nlh);
	msg = nlmsg_data(nlh);
	if (!netlink_capable(skb, CAP_NET_ADMIN)) {
		netlink_ack(skb, nlh, -EPERM, NULL);
		return;
	}
	if (len < (int)sizeof(*msg) || len > (int)sizeof(*msg) + RPITHREAD_MAX_PAYLOAD ||
	    memcmp(msg->magic, "NEX", 3) || msg->type != 0) {
		netlink_ack(skb, nlh, -EINVAL, NULL);
		return;
	}

	mutex_lock(&rpithread_lock);
	if (!rpithread_ifp)
		err = -ENODEV;
	else if (msg->set)
		err = brcmf_fil_cmd_data_set(rpithread_ifp, msg->cmd, msg->payload,
					     len - sizeof(*msg));
	else
		err = brcmf_fil_cmd_data_get(rpithread_ifp, msg->cmd, msg->payload,
					     len - sizeof(*msg));
	mutex_unlock(&rpithread_lock);

	reply = nlmsg_new(len, GFP_KERNEL);
	if (!reply)
		return;
	rnlh = nlmsg_put(reply, 0, nlh->nlmsg_seq, NLMSG_DONE, len, 0);
	if (!rnlh) {
		nlmsg_free(reply);
		return;
	}
	msg->set = err;
	memcpy(nlmsg_data(rnlh), msg, len);
	nlmsg_unicast(rpithread_sock, reply, NETLINK_CB(skb).portid);
}

void rpithread_attach(struct brcmf_if *ifp)
{
	if (ifp->ifidx || ifp->bsscfgidx)
		return;
	mutex_lock(&rpithread_lock);
	rpithread_ifp = ifp;
	mutex_unlock(&rpithread_lock);
}

void rpithread_detach(struct brcmf_if *ifp)
{
	mutex_lock(&rpithread_lock);
	if (rpithread_ifp == ifp)
		rpithread_ifp = NULL;
	mutex_unlock(&rpithread_lock);
}

int __init rpithread_init(void)
{
	struct netlink_kernel_cfg cfg = { .input = rpithread_input };

	rpithread_sock = netlink_kernel_create(&init_net, RPITHREAD_NETLINK, &cfg);
	return rpithread_sock ? 0 : -ENOMEM;
}

void rpithread_exit(void)
{
	netlink_kernel_release(rpithread_sock);
}
