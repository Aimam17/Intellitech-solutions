# Accessibility

The apps in `apps/` target WCAG 2.2 AA. Whether they meet it is to be confirmed by an audit with assistive technology
before launch.

* Semantic structure: headings in order, a label on every control, `lang` set, a skip link in the contractor app.
* Keyboard: everything reachable in order with a visible focus ring. The room editor also accepts JSON editing and
  room sizes as numbers, so dimensions never depend on dragging.
* Status is shown with text as well as colour (scale status, estimate status, gates).
* Images have text alternatives; previews say they are illustrative.
* Live regions announce updates; toasts use `role="status"`.
* Homeowner pages use 16 px text and 8–10 px control padding for touch.
* The 3D viewer is supplementary: every figure it shows is also in the takeoff, the rooms table and the proposal.
