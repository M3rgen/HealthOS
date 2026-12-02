# Body figure models (`body-male.<hash>.glb`, `body-female.<hash>.glb`)

HealthOS shows one of two morphable figures, bundled locally: `body-male.6d3e3553.glb` and
`body-female.02c401fc.glb`. The viewer fetches only the one it shows; no remote runtime request is
made. Both are generic people made for HealthOS. They depict no real person, and they contain
nothing from MakeHuman or from the earlier figure.

The two models and their textures are covered by the project's MIT licence; see [LICENSE.md](LICENSE.md).

## How they were made (November 20, 2026)

1. **Reference images.** For each figure, front, side and back reference images were generated with
   GPT Image 2.6 through Higgsfield from text prompts describing a generic adult in fitted dark
   training clothes, standing in a relaxed A-pose under even studio light. The prompts name no
   person and no reference photograph was used.
   - male: average healthy build, moderate muscle tone, about 20 % body fat;
   - female: slim-average healthy build, light muscle tone, about 22 % body fat.
2. **Mesh and textures.** The mesh and its textures were generated from those images with
   Higgsfield's "Multi-Image to 3D" (Meshy).
3. **Body variants.** For each figure, four variants (overweight, lean, muscular, low-muscle) were
   generated the same way (reference images from text prompts, then Multi-Image to 3D). The
   prompts name a body-fat percentage and weight at the same height:

   | target | male | female |
   | --- | --- | --- |
   | `fat_high` | about 35 % fat, 105 kg | about 40 % fat, 92 kg |
   | `fat_low` | about 8 % fat, 58 kg | about 14 % fat, 50 kg |
   | `muscle_high` | muscular, about 15 % fat, 88 kg | muscular, about 20 % fat, 70 kg |
   | `muscle_low` | untrained, about 20 % fat, 60 kg | untrained, about 26 % fat, 52 kg |

   These numbers describe what was asked for. The weights the viewer uses are measured instead
   (step 5); the fat percentages are still these nominal prompt values.
4. **Base mesh and morph targets.** With original Blender scripts (kept outside the repository), the
   basis mesh was welded, reduced to its largest connected part, decimated to 40,000 triangles and
   scaled to 1.75 m with the feet at y = 0. Each variant's shape was transferred onto the basis mesh
   as a morph target, so all five shapes share one topology and one texture set.
5. **Corrections (November 21, 2026).** The enclosed volume of every shape was measured at 1.75 m.
   It showed that some generated variants barely changed weight (the male low-muscle variant had
   almost the basis volume). With original scripts, without generating anything new, the targets
   were corrected by combining the existing displacement fields:
   - `fat_low` and `muscle_low` of both figures were made thinner, partly by subtracting a share
     of the opposite target (`fat_high` from limbs and chest, `muscle_high`), so each reads apart
     from the basis;
   - the belly of both `fat_high` targets was smoothed on the surface (a masked Taubin filter
     along the normal), which removes grooves and creases but keeps the large shape;
   - small clusters of flipped triangles were moved back; none are left on the man, a few remain
     at the lower edge of the woman's sports bra;
   - `muscle_high` was left as generated.

   The base colour and normal maps were corrected in the same UV layout: the shorts and bra edges
   and the waistband were repainted as one clean line (the generator had painted frayed brush
   strokes across them and the atlas padding bled light dots into them), and the normal map was
   flattened along those edges.

   Measured volumes, taken by the viewer as weights at about 1 kg per litre:

   | shape | male (L) | female (L) |
   | --- | ---: | ---: |
   | basis | 69.8 | 57.9 |
   | `fat_high` | 104.2 | 91.4 |
   | `fat_low` | 55.7 | 48.6 |
   | `muscle_high` | 86.8 | 74.9 |
   | `muscle_low` | 59.8 | 48.1 |

   `src/body-metrics.js` maps a profile onto these and is approximate. It bounds two shapes that are
   not believable at full strength: `fat_low` and `muscle_low` together (47.3 L male, 39.5 L female)
   are held so the sum of their weights stays at 1.25 for the man and 1.05 for the woman, which
   measures about as thin as the thinnest single target; and the woman's `muscle_high`, which is
   bodybuilder-like at full strength, stops at 0.6.
6. **Web packaging.** A small Node script on `@gltf-transform/core` 4.5.1 and sharp 0.35.5 (also
   outside the repository):
   - removed the emissive texture and set the emissive factor to 0;
   - base colour: the corrected 2048² PNG → 1024² lossy WebP (quality 90);
   - normal map: the corrected 2048² PNG → 512², rounded to 7 bits per channel, **lossless** WebP. Lossy WebP's
     4:2:0 chroma subsampling bends normals, so it is not used for normal maps;
   - metallic-roughness: 2048² JPEG → 1024² lossy WebP (quality 85); G is roughness, B (metallic)
     is close to 0, R is unused;
   - wrote `extras.healthos` on the scene (below);
   - then `npx @gltf-transform/cli@4.5.1 meshopt in.glb out.glb --quantize-texcoord 14`
     (`EXT_meshopt_compression`, `KHR_mesh_quantization`, `EXT_texture_webp`). The browser decodes
     with three's bundled `three/addons/libs/meshopt_decoder.module.js` (WebAssembly, needs
     `'wasm-unsafe-eval'` in the CSP).

   The texture sizes were chosen by rendering the real overview panel at 1440×900, 1920×1080 and
   2560×1440 (device pixel ratio 2; the viewer caps it at 1.75) with the 2048² textures, with 1024²
   textures and with this set. Across those the figure-only crops differed by a mean of at most
   0.22 of 255 per channel, and no difference was visible side by side; the larger textures were
   bytes nobody sees at panel size. Larger textures would matter only for a close-up view, which
   the interface does not have.

## Contents

Both files share this layout:

- **Mesh:** one mesh `Body` with a single material. glTF Y-up, feet at y = 0, 1.75 m tall at the
  basis, facing +Z. 40,000 triangles. POSITION, NORMAL, TANGENT and
  TEXCOORD_0.
- **Pose:** A-pose, arms about 30° from the torso, both feet flat on the floor.
- **Morph targets:** `fat_high`, `fat_low`, `muscle_high`, `muscle_low`, with POSITION and NORMAL
  deltas, default weights 0.
- **Material:** PBR with `baseColorTexture` (photographic skin, hair and painted clothing: shorts
  for the man, sports bra and shorts for the woman), `normalTexture` and
  `metallicRoughnessTexture`; double-sided as generated. The skin tone is in the texture, so no
  tint is applied.
- **Extras:** `extras.healthos` on the scene carries `figure` (`male` or `female`) and
  `suggestedNormalScale` with `max` 1, `min` 1, `exponent` 1 and `fatLowGain` 0, so the normal-map
  strength stays 1 for every shape. These normal maps hold face, hand and fabric detail baked from
  the generated mesh, not a separate muscle relief, so fading them under fat (as the earlier figure
  did) would flatten the face and hands without hiding anything.

| file | bytes | base colour | normal | metallic-roughness |
| --- | ---: | ---: | ---: | ---: |
| `body-male.6d3e3553.glb` | 934,564 | 72,878 | 131,516 | 19,566 |
| `body-female.02c401fc.glb` | 1,150,856 | 131,290 | 231,204 | 39,282 |

The file name carries the first 8 hex digits of the file's SHA-256, so `/models` can be served
with an immutable cache header; a changed model needs a new name and an update of `MODEL_URLS` in
`src/body.js`.

## Known defects

Left for a later pass: muscle shading painted into the base colour still shows faintly on the
overweight belly; a grey patch on top of the man's hair; a seam notch at the man's shoulder; a dark
strip under the fold of the man's shorts and a thin light band along the woman's neckline, both
seen only up close; a few flipped triangles at the lower edge of the woman's sports bra in
`fat_high` and `muscle_low`; hands and feet do not change with body shape.

The viewer does not let the figure receive shadows (`src/body-model.js`): the key light's shadow
of the torso on the arm and of one leg on the other was hard-edged at several turn angles. The
figure still casts its floor shadow.

## Historical note

The earlier `body.d736859b.glb`, a single male figure built from MakeHuman CC0 assets, and its
bundled CC0 licence text were removed from the repository on November 20, 2026. They remain in the
Git history.
