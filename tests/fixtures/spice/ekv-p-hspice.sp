pch_ekv reproduces run S20261117T063012Z-7f3a (mosfet.idvd)
* b1500-test-agent compact model export (ekv, hspice); derived values, not measurements
* run S20261117T063012Z-7f3a, recipe mosfet.idvd, backend sim (SIMULATED data)
* parameters given to export_spice_netlist: vt0=-0.42 n=1.3 beta=0.002 theta=0.2 lambda=0.05 rs=20; polarity p; T = 300 K
* error on this run: rms_rel 0.1573701, rms_log 0.9370811 decades over 123 points
* the measured drain current is -I(VD)
.subckt pch_ekv d g s b
RD d di 20
RS s si 20
G1 si di CUR='3.475295e-06*(log(1+exp((((V(b,g)-(0.42))/1.3)-V(b,si))/0.051704))*
+ log(1+exp((((V(b,g)-(0.42))/1.3)-V(b,si))/0.051704))-log(1+exp((((V(b,g)-(0.42))/1.3)-V(b,di))/0.051704))*
+ log(1+exp((((V(b,g)-(0.42))/1.3)-V(b,di))/0.051704)))*(1+0.05*abs(V(b,di)-V(b,si)))/(1+0.2*
+ 0.0672152*log(1+exp((V(b,g)-(0.42)-1.3*min(V(b,si),V(b,di)))/0.0672152)))'
.ends pch_ekv
X1 d g s s pch_ekv
VG g 0 DC -0.8
VD d 0 DC 0
VS s 0 DC 0
.dc VD 0 -2 -0.05 VG -0.8 -1.6 -0.4
.print dc I(VD)
.end
