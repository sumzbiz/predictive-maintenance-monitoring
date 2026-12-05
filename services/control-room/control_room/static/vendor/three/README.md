# three.js (vendored)

Kept here so the 3D view works with no internet (the demo PC may be offline).

- Package: `three` **0.187.0** from npm (`npm pack three`), MIT licence (see LICENSE.txt).
- Checked: the tarball's sha512 matched npm's published `dist.integrity`
  (`sha512-Qiu7R+Cmh8CstZsY1uJOSWnVlfo7ZtNLV7mF8Jltk3LB3AtDu9cRZlcnRKkAk8Y4z6KKw35z7Y7Urd7jWY8etA==`).
- Files copied unchanged: `build/three.module.js`, `build/three.core.js`,
  `examples/jsm/controls/OrbitControls.js`.
- `index.html` maps the bare import `"three"` to `three.module.js` with an import map.

To update: `npm pack three@<version>`, check the integrity, copy the same three files.
