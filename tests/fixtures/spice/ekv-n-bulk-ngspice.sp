nch_ekv reproduces run S20261117T063012Z-7f3a (mosfet.idvd)
* b1500-test-agent compact model export (ekv, ngspice); derived values, not measurements
* run S20261117T063012Z-7f3a, recipe mosfet.idvd, backend sim (SIMULATED data)
* parameters given to export_spice_netlist: vt0=0.42 n=1.3 beta=0.002 theta=0.2 lambda=0.05 rs=20; polarity n; T = 300 K
* error on this run: rms_rel 0.1573701, rms_log 0.9370811 decades over 123 points
* the measured drain current is -I(VD)
.subckt nch_ekv d g s b
RD d di 20
RS s si 20
B1 di si I=3.475295e-06*(ln(1+exp((((V(g,b)-(0.42))/1.3)-V(si,b))/0.051704))*
+ ln(1+exp((((V(g,b)-(0.42))/1.3)-V(si,b))/0.051704))-ln(1+exp((((V(g,b)-(0.42))/1.3)-V(di,b))/0.051704))*
+ ln(1+exp((((V(g,b)-(0.42))/1.3)-V(di,b))/0.051704)))*(1+0.05*abs(V(di,b)-V(si,b)))/(1+0.2*
+ 0.0672152*ln(1+exp((V(g,b)-(0.42)-1.3*min(V(si,b),V(di,b)))/0.0672152)))
.ends nch_ekv
X1 d g s b nch_ekv
VG g 0 DC 0.8
VD d 0 DC 0
VS s 0 DC 0
VB b 0 DC -0.5
.dc VD 0 2 0.05 VG 0.8 1.6 0.4
.print dc I(VD)
.end
