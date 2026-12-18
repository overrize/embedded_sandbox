#ifndef MDL_BUS_ESP_H
#define MDL_BUS_ESP_H

#include "mdl_bus_api.h"
#include "mdl_instance.h"

void mdl_bus_esp_init(void);
const mdl_bus_api_t *mdl_bus_esp_get_api(void);

/* K5.6-B Transactional bus resource COMMIT / ROLLBACK hooks */
void mdl_bus_esp_commit(mdl_inst_id_t old_inst, mdl_inst_id_t new_inst);
void mdl_bus_esp_rollback(mdl_inst_id_t failed_inst);

#endif /* MDL_BUS_ESP_H */
