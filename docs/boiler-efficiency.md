# Estimated boiler efficiency

In **Comfort and boiler control > Boiler sources and limits**, optionally select
**British Gas 430/i - natural gas (estimated)** as the efficiency profile. It is
**disabled by default**, including for existing/imported configurations. This adds
an **Estimated boiler efficiency** diagnostic; it never changes boiler control.
Configure measured return temperature, burner modulation (%) and heating-active
inputs whose off/on transitions represent boiler burns.

This is a **gross-basis, full-load reference**, not measured efficiency or an
estimate corrected for actual burner load. Between 30 and 60 C return temperature:

`efficiency_percent = 100 * 0.901 * (31.8 - 1.8 * (return_c - 30) / 30) / 30.9`

The whole-percent display is about 93% at 30 C, 90% at 45 C and 87% at 60 C.
The [430/i manual, page 6](https://www.freeboilermanuals.com/assets/pdf/British-Gas/BG-430i-Jun.pdf)
provides the 50/30 and 80/60 C full-load test points (20 K differential).
Linear interpolation, ignoring actual temperature differential and part-load
behaviour, is an approximation. The 0.901 natural-gas net-to-gross factor is
[indicative, not measured fuel composition](https://files.bregroup.com/bre-co-uk-file-library-copy/filelibrary/SAP/2016/CALCM-02---SAP-2016-SEASONAL-EFFICIENCY-VALUES-FOR-BOILERS--ALL-FUELS----DRAFT8.pdf).

A value needs an observed uninterrupted burn of at least five minutes, firing
confirmation and return/modulation readings reported within five minutes and
since ignition. Five minutes excludes startup; it does not prove steady state.
Off, unavailable/stale inputs and temperatures outside 30-60 C show **unknown**,
with a reason in the sensor's `status` attribute. Restarting mid-burn waits for the
next observed ignition, as does a gap after valid firing evidence, including
during startup. This is not combustion analysis, daily/seasonal efficiency or
verified energy savings. There
is no invented cycling-loss penalty or confidence interval; actual efficiency
can differ by several percentage points. Long-term-statistics averaging is not
enabled because a mean of these estimates is not fuel-weighted efficiency.

## Between burns and rolling averages

The estimate above is unknown whenever the burner is off, so the sensor also carries
`last_burn_efficiency` (the heat-weighted mean of the current or most recent burn) and
`last_burn_ended_at`. Two further diagnostics, **Estimated boiler efficiency (24 hours)** and
**(7 days)**, give a rolling mean of the same estimate, weighted by burner modulation x time
(a stand-in for gas burnt, not a metered quantity). Their attributes split heating from hot
water and show the firing minutes in the window; the state is unknown when the window has no
valid firing. The 5-minute buckets (7 days) are kept in the boiler control store, so a restart
keeps the history. They carry the same limits as the estimate: a manufacturer full-load
reference from return temperature, not metered efficiency. The control report's boiler block
includes the same figures.

The **Burner starts**, **Mean burn length** and **Cycling-adjusted boiler efficiency** diagnostics add what the firing estimate leaves out. Burns are recorded from the burner modulation entity's state changes (7 days kept). The adjusted figure is the rolling firing estimate multiplied by `fuel / (fuel + starts x 0.02 kWh)`, where fuel is the profile's nominal input (30 kW) x modulation x time and 0.02 kWh per start is an assumed loss for purge, ignition and reheating the boiler, not a measurement. A house that starts the burner dozens of times a day scores well below one with a few long burns. Burns with gaps, unavailable readings or an HA restart in them are not counted.
