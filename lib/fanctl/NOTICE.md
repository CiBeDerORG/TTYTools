# Vendored fan controller

TTYTools vendors the C AppleSMC controller from
beomwookang/macos-fan-control, upstream version 1.4.0, under the MIT License.
The original MIT license is preserved in this directory.

TTYTools changes the default sensor selection to GPU-only for the normal fan
curve, adds a separate all-sensor emergency temperature set, and gives the
pause-file and configuration paths TTYTools-specific names. The fan control
algorithm and SMC access layer otherwise remain based on upstream.
