/* Drives the analog_bridge module without LiteX or Verilator.
 *
 * The module is linked directly and registered through the same entry point the
 * simulation loads from the shared object, then exercised through the same
 * ext_module_s callbacks that sim.c uses.  This is what makes the module test
 * a real functional check rather than a compile check.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "error.h"
#include "modules.h"

int analog_bridge_register(int (*register_module)(struct ext_module_s *));

static struct ext_module_s *registered;

static int capture(struct ext_module_s *module)
{
  registered = module;
  return RC_OK;
}

static char *read_file(const char *path)
{
  FILE *f = fopen(path, "rb");
  long size;
  char *buffer;
  if(!f) {
    fprintf(stderr, "harness: cannot open %s\n", path);
    return NULL;
  }
  fseek(f, 0, SEEK_END);
  size = ftell(f);
  rewind(f);
  buffer = (char *)malloc((size_t)size + 1);
  if(!buffer) {
    fclose(f);
    return NULL;
  }
  if(fread(buffer, 1, (size_t)size, f) != (size_t)size) {
    fclose(f);
    free(buffer);
    return NULL;
  }
  buffer[size] = '\0';
  fclose(f);
  return buffer;
}

int main(int argc, char **argv)
{
  char *args;
  void *session = NULL;
  struct ext_module_s *module;
  char en = 0;
  char cmp = 0;
  char spare = 0;
  struct pad_s pads[4];
  struct pad_list_s plist;
  int i, ret;

  if(argc < 2) {
    fprintf(stderr, "harness: usage: %s <args.json> [missing_pad]\n", argv[0]);
    return 2;
  }
  args = read_file(argv[1]);
  if(!args)
    return 2;
  if(analog_bridge_register(capture) != RC_OK || !registered) {
    fprintf(stderr, "harness: module registration failed\n");
    return 2;
  }
  module = registered;

  if(module->start(NULL) != RC_OK) {
    fprintf(stderr, "harness: start failed\n");
    return 2;
  }
  ret = module->new_sess(&session, args);
  free(args);
  if(ret != RC_OK) {
    printf("new_sess_rejected=%d\n", ret);
    return (argc > 2 && !strcmp(argv[2], "expect_reject")) ? 0 : 1;
  }
  if(session == NULL) {
    fprintf(stderr, "harness: new_sess returned no session\n");
    return 1;
  }

  memset(pads, 0, sizeof(pads));
  pads[0].name = "en";
  pads[0].len = 1;
  pads[0].signal = &en;
  pads[1].name = "cmp";
  pads[1].len = 1;
  pads[1].signal = &cmp;
  pads[2].name = "spare";
  pads[2].len = 1;
  pads[2].signal = &spare;
  pads[3].name = NULL;
  plist.name = "analog_bridge";
  plist.pads = pads;
  plist.index = 0;
  plist.next = NULL;

  if(argc > 2 && !strcmp(argv[2], "missing_pad")) {
    pads[0].name = "another_signal";
    ret = module->add_pads(session, &plist);
    printf("add_pads_rejected=%d\n", ret);
    module->close(session);
    return (ret != RC_OK) ? 0 : 1;
  }

  ret = module->add_pads(session, &plist);
  if(ret != RC_OK) {
    fprintf(stderr, "harness: add_pads failed\n");
    module->close(session);
    return 1;
  }

  for(i = 0; i < 20; i++) {
    if(i == 5)
      en = 1;
    if(/* 10 ns per tick: the response crosses 0.6 V at about 12 ns */
        module->tick(session, (uint64_t)i * 10000ULL) != RC_OK) {
      fprintf(stderr, "harness: tick %d failed\n", i);
      module->close(session);
      return 1;
    }
  }
  printf("en=%d cmp=%d\n", en, cmp);
  module->close(session);
  if(cmp != 1) {
    fprintf(stderr, "harness: the a2d pin was never driven high\n");
    return 1;
  }
  return 0;
}
