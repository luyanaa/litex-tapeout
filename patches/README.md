# Dependency patches

`litex-jtag-phy-create-domain.patch` adds the backward-compatible
`create_jtag_domain=False` keyword to the vendored LiteX `JTAGPHY`.  The ASIC
integration uses it so the TAP can own the rising-edge TCK domain and its
`trst_n` reset while the PHY resolves `sync.jtag` against that domain without
creating a second sibling clock.

Apply it when the `deps/litex` submodule is at the pinned revision but the
local checkout has not already been patched:

```sh
git -C deps/litex apply ../../patches/litex-jtag-phy-create-domain.patch
```

The main repository keeps the patch text so the dependency change is reviewable
independently of the submodule pointer.
