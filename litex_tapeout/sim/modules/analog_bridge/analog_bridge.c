/* analog_bridge: LiteX simulation module for the analog/digital boundary.
 *
 * Scope, stated honestly: this module is the *digital-side* half of the
 * coupling.  It does not embed a circuit solver; inside the Verilator loop it
 *
 *   - samples the declared d2a pads on every tick and writes a timestamped
 *     event trace, and
 *   - applies a previously computed a2d response timeline through the declared
 *     threshold/hysteresis model.
 *
 * That is the C2 "sampled coupling" iteration: the RTL run records what it does
 * to the boundary, the analog island is solved against that record
 * (litex_tapeout/sim/cosim.py), the resulting response is replayed into the next
 * RTL run.  The alternative -- pausing the solver mid-transient -- needs
 * ngSpice_Init_Sync and an event-driven scheduler; it is a separate backend and
 * is deliberately not pretending to be here.
 *
 * Fail closed: a declared contract or netlist that does not exist, a pad that
 * cannot be resolved, or an unparsable response file make the module return
 * RC_ERROR instead of simulating a silently ideal boundary.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <json-c/json.h>

#include "error.h"
#include "modules.h"

#define MAX_PINS 32
#define MAX_NAME 96

enum pin_direction { PIN_D2A = 0, PIN_A2D = 1 };

struct pin_s {
  char name[MAX_NAME];
  char pad_name[MAX_NAME];
  enum pin_direction direction;
  double v_low, v_high, threshold, hysteresis;
  char *pad;      /* 1-bit signal in the Verilator model */
  int level;      /* last level this module drove/observed */
};

struct sample_s {
  double time;
  double volts;
};

struct session_s {
  struct pin_s pins[MAX_PINS];
  int npins;
  FILE *trace;
  struct sample_s *response;
  int nresponse;
  char netlist[512];
  char contract[512];
  unsigned long long n_events;
  unsigned long long n_samples;
};

static int litex_sim_module_pads_get(struct pad_s *pads, char *name, void **signal)
{
  int i;
  if(!pads || !name || !signal)
    return RC_INVARG;
  *signal = NULL;
  for(i = 0; pads[i].name; i++) {
    if(!strcmp(pads[i].name, name)) {
      *signal = pads[i].signal;
      break;
    }
  }
  return RC_OK;
}

static int file_readable(const char *path)
{
  FILE *f;
  if(!path || !path[0])
    return 0;
  f = fopen(path, "r");
  if(!f)
    return 0;
  fclose(f);
  return 1;
}

static int load_response(struct session_s *s, const char *path)
{
  FILE *f;
  char line[256];
  int capacity = 64;

  f = fopen(path, "r");
  if(!f) {
    eprintf("cannot open a2d response file %s\n", path);
    return RC_ERROR;
  }
  s->response = (struct sample_s *)malloc(sizeof(struct sample_s) * capacity);
  if(!s->response) {
    fclose(f);
    return RC_NOENMEM;
  }
  while(fgets(line, sizeof(line), f)) {
    double time, volts;
    if(line[0] == '#' || line[0] == '\n')
      continue;
    if(sscanf(line, "%lf %lf", &time, &volts) != 2) {
      eprintf("malformed response row: %s\n", line);
      fclose(f);
      return RC_ERROR;
    }
    if(s->nresponse == capacity) {
      struct sample_s *grown;
      capacity *= 2;
      grown = (struct sample_s *)realloc(s->response, sizeof(struct sample_s) * capacity);
      if(!grown) {
        fclose(f);
        return RC_NOENMEM;
      }
      s->response = grown;
    }
    s->response[s->nresponse].time = time;
    s->response[s->nresponse].volts = volts;
    s->nresponse++;
  }
  fclose(f);
  if(s->nresponse == 0) {
    eprintf("a2d response file %s has no sample\n", path);
    return RC_ERROR;
  }
  return RC_OK;
}

static double response_at(struct session_s *s, double time)
{
  int i;
  if(s->nresponse == 0)
    return 0.0;
  if(time <= s->response[0].time)
    return s->response[0].volts;
  for(i = 1; i < s->nresponse; i++) {
    if(time <= s->response[i].time) {
      double span = s->response[i].time - s->response[i - 1].time;
      double fraction;
      if(span <= 0.0)
        return s->response[i].volts;
      fraction = (time - s->response[i - 1].time) / span;
      return s->response[i - 1].volts + fraction * (s->response[i].volts - s->response[i - 1].volts);
    }
  }
  return s->response[s->nresponse - 1].volts;
}

static int copy_string(char *target, size_t size, const char *source)
{
  if(!source || strlen(source) >= size) {
    eprintf("string %s does not fit in %zu bytes\n", source ? source : "(null)", size);
    return RC_INVARG;
  }
  strncpy(target, source, size - 1);
  target[size - 1] = '\0';
  return RC_OK;
}

static int parse_pins(struct session_s *s, json_object *pins)
{
  int i, count;
  if(!pins || json_object_get_type(pins) != json_type_array) {
    eprintf("args.pins must be an array\n");
    return RC_JSERROR;
  }
  count = json_object_array_length(pins);
  if(count == 0 || count > MAX_PINS) {
    eprintf("args.pins must declare 1..%d pins, got %d\n", MAX_PINS, count);
    return RC_INVARG;
  }
  for(i = 0; i < count; i++) {
    json_object *entry = json_object_array_get_idx(pins, i);
    json_object *value = NULL;
    struct pin_s *pin = &s->pins[i];
    const char *direction;

    memset(pin, 0, sizeof(*pin));
    pin->v_low = 0.0;
    pin->v_high = 1.2;
    pin->threshold = 0.6;
    pin->hysteresis = 0.05;
    if(!json_object_object_get_ex(entry, "name", &value))
      return RC_JSERROR;
    if(copy_string(pin->name, MAX_NAME, json_object_get_string(value)) != RC_OK)
      return RC_INVARG;
    if(!json_object_object_get_ex(entry, "pad", &value))
      return RC_JSERROR;
    if(copy_string(pin->pad_name, MAX_NAME, json_object_get_string(value)) != RC_OK)
      return RC_INVARG;
    if(!json_object_object_get_ex(entry, "direction", &value))
      return RC_JSERROR;
    direction = json_object_get_string(value);
    if(!strcmp(direction, "d2a"))
      pin->direction = PIN_D2A;
    else if(!strcmp(direction, "a2d"))
      pin->direction = PIN_A2D;
    else {
      eprintf("pin %s: direction must be d2a or a2d, got %s\n", pin->name, direction);
      return RC_INVARG;
    }
    if(json_object_object_get_ex(entry, "v_low", &value))
      pin->v_low = json_object_get_double(value);
    if(json_object_object_get_ex(entry, "v_high", &value))
      pin->v_high = json_object_get_double(value);
    if(json_object_object_get_ex(entry, "threshold", &value))
      pin->threshold = json_object_get_double(value);
    if(json_object_object_get_ex(entry, "hysteresis", &value))
      pin->hysteresis = json_object_get_double(value);
    if(pin->v_high <= pin->v_low) {
      eprintf("pin %s: v_high must exceed v_low\n", pin->name);
      return RC_INVARG;
    }
  }
  s->npins = count;
  return RC_OK;
}

static int analog_bridge_start(void *sess)
{
  (void)sess;
  return RC_OK;
}

static int analog_bridge_new(void **sess, char *args)
{
  struct session_s *s;
  json_object *root = NULL;
  json_object *value = NULL;
  const char *trace_path;
  int ret = RC_OK;

  if(!sess) {
    eprintf("invalid session pointer\n");
    return RC_INVARG;
  }
  s = (struct session_s *)malloc(sizeof(struct session_s));
  if(!s)
    return RC_NOENMEM;
  memset(s, 0, sizeof(*s));
  *sess = s;

  root = json_tokener_parse(args ? args : "{}");
  if(!root) {
    eprintf("cannot parse module args\n");
    return RC_JSERROR;
  }
  if(!json_object_object_get_ex(root, "contract", &value)) {
    eprintf("args.contract is required: the module must know which boundary it implements\n");
    ret = RC_JSERROR;
    goto out;
  }
  ret = copy_string(s->contract, sizeof(s->contract), json_object_get_string(value));
  if(ret != RC_OK)
    goto out;
  if(!file_readable(s->contract)) {
    eprintf("boundary contract %s does not exist\n", s->contract);
    ret = RC_ERROR;
    goto out;
  }
  if(json_object_object_get_ex(root, "netlist", &value)) {
    ret = copy_string(s->netlist, sizeof(s->netlist), json_object_get_string(value));
    if(ret != RC_OK)
      goto out;
    if(!file_readable(s->netlist)) {
      eprintf("analog netlist %s does not exist\n", s->netlist);
      ret = RC_ERROR;
      goto out;
    }
  }
  if(!json_object_object_get_ex(root, "trace", &value)) {
    eprintf("args.trace is required: without a trace the run records nothing\n");
    ret = RC_JSERROR;
    goto out;
  }
  trace_path = json_object_get_string(value);
  s->trace = fopen(trace_path, "w");
  if(!s->trace) {
    eprintf("cannot open trace file %s for writing\n", trace_path);
    ret = RC_ERROR;
    goto out;
  }
  if(json_object_object_get_ex(root, "response", &value)) {
    ret = load_response(s, json_object_get_string(value));
    if(ret != RC_OK)
      goto out;
  }
  if(!json_object_object_get_ex(root, "pins", &value)) {
    eprintf("args.pins is required\n");
    ret = RC_JSERROR;
    goto out;
  }
  ret = parse_pins(s, value);

out:
  json_object_put(root);
  return ret;
}

static int analog_bridge_add_pads(void *sess, struct pad_list_s *plist)
{
  struct session_s *s = (struct session_s *)sess;
  struct pad_s *pads;
  int i;

  if(!s || !plist || !plist->pads) {
    eprintf("invalid pads for interface %s\n", plist && plist->name ? plist->name : "(null)");
    return RC_INVARG;
  }
  pads = plist->pads;
  for(i = 0; i < s->npins; i++) {
    void *signal = NULL;
    int ret = litex_sim_module_pads_get(pads, s->pins[i].pad_name, &signal);
    if(ret != RC_OK || !signal) {
      eprintf("could not find pad %s for bridge pin %s on interface %s\n",
              s->pins[i].pad_name, s->pins[i].name, plist->name);
      return RC_ERROR;
    }
    s->pins[i].pad = (char *)signal;
  }
  return RC_OK;
}

static void record_event(struct session_s *s, const struct pin_s *pin,
                         uint64_t time_ps, double volts)
{
  if(!s->trace)
    return;
  fprintf(s->trace, "{\"t_ps\": %llu, \"pin\": \"%s\", \"direction\": \"%s\", "
                    "\"level\": %d, \"volts\": %.9g}\n",
          (unsigned long long)time_ps, pin->name,
          pin->direction == PIN_D2A ? "d2a" : "a2d", pin->level, volts);
  s->n_events++;
  fflush(s->trace);
}

static int analog_bridge_tick(void *sess, uint64_t time_ps)
{
  struct session_s *s = (struct session_s *)sess;
  double now = (double)time_ps * 1e-12;
  int i;

  if(!s)
    return RC_INVARG;
  s->n_samples++;
  for(i = 0; i < s->npins; i++) {
    struct pin_s *pin = &s->pins[i];
    if(!pin->pad) {
      eprintf("bridge pin %s has no pad; add_pads did not run\n", pin->name);
      return RC_ERROR;
    }
    if(pin->direction == PIN_D2A) {
      int level = (*pin->pad) ? 1 : 0;
      if(level != pin->level) {
        pin->level = level;
        record_event(s, pin, time_ps, level ? pin->v_high : pin->v_low);
      }
    } else {
      double volts = response_at(s, now);
      double high = pin->threshold + pin->hysteresis / 2.0;
      double low = pin->threshold - pin->hysteresis / 2.0;
      int level = pin->level;
      if(level == 0 && volts >= high)
        level = 1;
      else if(level == 1 && volts <= low)
        level = 0;
      if(level != pin->level) {
        pin->level = level;
        *pin->pad = (char)level;
        record_event(s, pin, time_ps, volts);
      }
    }
  }
  return RC_OK;
}

static int analog_bridge_close(void *sess)
{
  struct session_s *s = (struct session_s *)sess;
  if(!s)
    return RC_INVARG;
  if(s->trace) {
    fprintf(s->trace, "{\"summary\": true, \"ticks\": %llu, \"events\": %llu, "
                      "\"contract\": \"%s\"}\n",
            s->n_samples, s->n_events, s->contract);
    fclose(s->trace);
    s->trace = NULL;
  }
  free(s->response);
  free(s);
  return RC_OK;
}

static struct ext_module_s ext_mod = {
  "analog_bridge",
  analog_bridge_start,
  analog_bridge_new,
  analog_bridge_add_pads,
  analog_bridge_close,
  analog_bridge_tick
};

#ifdef ANALOG_BRIDGE_HARNESS
/* The test harness links the module directly instead of dlopen-ing the .so. */
int analog_bridge_register(int (*register_module)(struct ext_module_s *))
{
  return register_module(&ext_mod);
}
#else
int litex_sim_ext_module_init(int (*register_module)(struct ext_module_s *))
{
  return register_module(&ext_mod);
}
#endif
