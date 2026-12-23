# ECO: insert antenna diode ANTENNA_33 directly under the long M2 trunk of
# net12 and connect it with a single Via1_VV, so the diode diffusion enters
# the M2 antenna node of _25347_/D.  Validated on a throwaway copy by oracle:
# check_antennas -> 0 net / 0 pin violations.
import odb

SRC_ODB = "/home/yanlu/litex-tapeout/flow/gf180/vexriscv/runs/vexriscv-signoff-1797978118/45-openroad-detailedrouting/vexriscv.odb"
DST_ODB = "/home/yanlu/litex-tapeout/flow/gf180/vexriscv/eco/vexriscv-signoff-1797978118/45-openroad-detailedrouting/vexriscv.odb"

db = odb.dbDatabase.create()
odb.read_db(db, SRC_ODB)

block = db.getChip().getBlock()
net12 = block.findNet("net12")
vdd = block.findNet("VDD")
vss = block.findNet("VSS")
assert net12 is not None and net12.getWireType() == "ROUTED"
assert block.findInst("ANTENNA_33") is None

master = db.findMaster("gf180mcu_fd_sc_mcu7t5v0__antenna")
assert master is not None

inst = odb.dbInst.create(block, master, "ANTENNA_33")
inst.setOrient("MX")  # ODB MX -> DEF FS, matches ROW_257_2
inst.setLocation(1258880, 2046240)  # 629.44um, 1023.12um
inst.setPlacementStatus("PLACED")

for pin, net in [
    ("I", net12),
    ("VDD", vdd),
    ("VNW", vdd),
    ("VSS", vss),
    ("VPW", vss),
]:
    it = inst.findITerm(pin)
    assert it is not None, pin
    it.connect(net)

# append via-only path to the existing wire (do not overwrite original route)
wire = net12.getWire()
enc = odb.dbWireEncoder()
enc.append(wire)
enc.newPath(db.getTech().findLayer("Metal1"), "ROUTED")
enc.addPoint(1259440, 2050000)
via = next(v for v in db.getTech().getVias() if v.getName() == "Via1_VV")
enc.addTechVia(via)
enc.end()

odb.write_db(db, DST_ODB)
print("wrote", DST_ODB, "instances:", len(list(block.getInsts())))
