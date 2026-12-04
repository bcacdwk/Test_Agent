pch_level1 reproduces run S20261117T063012Z-7f3a (mosfet.idvd)
* b1500-test-agent compact model export (level1, hspice); derived values, not measurements
* run S20261117T063012Z-7f3a, recipe mosfet.idvd, backend sim (SIMULATED data)
* parameters given to export_spice_netlist: vto=-0.5 beta=0.001 lambda=0.04; polarity p; T = 300 K
* error on this run: rms_rel 0.01960785, rms_log 0.008600176 decades over 118 points
* the measured drain current is -I(VD)
* no geometry given: W = L = 1u, KP = beta
.model pch_level1 PMOS (LEVEL=1 VTO=-0.5 KP=0.001 LAMBDA=0.04
+ GAMMA=0 PHI=0.6)
M1 d g s s pch_level1 W=1u L=1u
VG g 0 DC -0.8
VD d 0 DC 0
VS s 0 DC 0
.dc VD 0 -2 -0.05 VG -0.8 -1.6 -0.4
.print dc I(VD)
.end
