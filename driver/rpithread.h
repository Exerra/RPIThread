/* SPDX-License-Identifier: GPL-2.0-only */
#ifndef RPITHREAD_H
#define RPITHREAD_H

struct brcmf_if;

int rpithread_init(void);
void rpithread_exit(void);
void rpithread_attach(struct brcmf_if *ifp);
void rpithread_detach(struct brcmf_if *ifp);

#endif
