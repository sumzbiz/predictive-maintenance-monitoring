# three.js (vendored)

Kept here so the 3D view works with no internet (the demo PC may be offline).

- Package: `three` **0.187.0** from npm (`npm pack three`), MIT licence (see LICENSE.txt).
- Checked: the tarball's sha512 matched npm's published `dist.integrity`
  (`sha512-Qiu7R+Cmh8CstZsY1uJOSWnVlfo7ZtNLV7mF8Jltk3LB3AtDu9cRZlcnRKkAk8Y4z6KKw35z7Y7Urd7jWY8etA==`).
- Files copied unchanged: `build/three.module.js`, `build/three.core.js`, and from
  `examples/jsm/` into `addons/` (same folders): `controls/OrbitControls.js`,
  `postprocessing/{EffectComposer,RenderPass,UnrealBloomPass,OutputPass,Pass,ShaderPass,MaskPass}.js`,
  `shaders/{CopyShader,LuminosityHighPassShader,OutputShader}.js`, `objects/Reflector.js`.
- `index.html` maps `"three"` to `three.module.js` and `"three/addons/"` to `addons/` with an
  import map, the same names three.js's own documentation uses.

To update: `npm pack three@<version>`, check the integrity, copy the same files.
