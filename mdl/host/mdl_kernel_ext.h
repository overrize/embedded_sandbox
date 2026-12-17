#ifndef MDL_KERNEL_EXT_H
#define MDL_KERNEL_EXT_H

#include <stdint.h>
#include "host_api.h"
#include "mdl_service_api.h"

/*
 * Microkernel Host Extension ABI (K2 / K3 / K4).
 *
 * Appended strictly AFTER host_api_t so legacy ABI v10 modules remain 100%
 * binary-compatible, while K2/K3/K4 dynamic drivers & apps discover microkernel
 * services (Service Broker, Two-Stage IRQ Router, Device-Agnostic Bus Primitives)
 * via mdl_host_get_kernel_ext(host).
 */

#define MDL_KERNEL_EXT_MAGIC   0x4B455854u /* 'KEXT' */
#define MDL_KERNEL_EXT_VERSION 1u

/* Forward declarations for K3 IRQ Router and K4 Device-Agnostic Bus Primitives. */
typedef struct mdl_irq_api mdl_irq_api_t;
typedef struct mdl_bus_api mdl_bus_api_t;

typedef struct {
    host_api_t               base;
    uint32_t                 ext_magic;
    uint32_t                 ext_version;
    const mdl_service_api_t *svc;
    const mdl_irq_api_t     *irq;
    const mdl_bus_api_t     *bus;
} mdl_host_kernel_ext_t;

static inline const mdl_host_kernel_ext_t *mdl_host_get_kernel_ext(const host_api_t *host)
{
    if (host == NULL || host->abi_ver != HOST_API_ABI_VERSION) {
        return NULL;
    }
    const mdl_host_kernel_ext_t *ext = (const mdl_host_kernel_ext_t *)host;
    if (ext->ext_magic != MDL_KERNEL_EXT_MAGIC || ext->ext_version < MDL_KERNEL_EXT_VERSION) {
        return NULL;
    }
    return ext;
}

#endif /* MDL_KERNEL_EXT_H */
