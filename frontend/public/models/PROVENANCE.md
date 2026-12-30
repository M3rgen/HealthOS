# Body figure models

## Atlas athlete (`atlas-male.<hash>.glb`, December 2026)

`atlas-male.a72001cc.glb` is the male athlete of the Atlas figure design. It is bundled locally;
nothing is fetched from another origin. A female Atlas athlete is not included in this repository yet.

### How it was made (December 12, 2026)

1. **Image.** The athlete's image was made with OpenAI image generation on December 12, 2026, from a
   text description of a fictional person. The generated file carries a C2PA manifest saying so.
2. **Mesh.** The mesh was built locally by script in Blender 5.3.1 (GPL, used only as a tool) from
   that image: cross-sections measured on it, seven shells, a 19-joint armature, and the
   image projected as the texture. It was exported with the Khronos glTF exporter for Blender. No
   asset library, base body or 3D generation service is in this file.

### Web packaging (December 19, 2026)

A small Node script on `@gltf-transform/core`, `functions` and `extensions` 4.5.1, meshoptimizer
1.2.0 and sharp 0.35.5 (kept outside the repository):

- cropped the texture to the athlete and moved the UVs onto the crop: the texture is the athlete's
  crop of the generated image;
- stored it as lossy WebP (quality 90) with lossless alpha, so the viewer's alpha test cuts the
  same outline; the generated image's C2PA manifest is not carried into this cropped image;
- then applied what `npx @gltf-transform/cli@4.5.1 meshopt in.glb out.glb --quantize-texcoord 14`
  applies (reorder, quantize, `EXT_meshopt_compression` with filters), with one change: **POSITION
  stays 32-bit float**. The Atlas motion code reads model-space `position.y` (neck and sleeve
  weights, breathing); with quantized positions three's loader hands the shader normalized
  integers in −1 to 1 and keeps the scale in the skin, so heights would be wrong. Normals are
  8-bit octahedral, UVs 14 bits, weights 8 bits (`KHR_mesh_quantization`). Nothing was decimated.

The packaged file was checked with the Khronos glTF-Validator 2.0.0-dev.3.10, also on a decoded
copy: no errors; seven warnings that the skinned shells are not root nodes, as in the Blender
export. Loaded with three.js 0.186.1, it has the same triangles, joint names and bounds as the
export, and an unlit render differs from the export's by a mean of 0.27 of 255 per channel.

### Contents

- **Meshes:** seven skinned shells (`Shell_arm_L`, `Shell_arm_R`, `Shell_core`, `Shell_head`,
  `Shell_leg_L`, `Shell_leg_R`, `Shell_neck`), each with a `Porcelain` part (textured, alpha) and
  a `Pearl` part (untextured). 85,906 vertices, 165,876 triangles. glTF Y-up, feet at about
  y = 0, about 1.82 m tall, facing +Z.
- **Skin:** `Athlete`, 19 joints: `hips`, `spine`, `chest`, `neck`, `head`, `clavicle`, `upper`,
  `lower` and `hand` per arm, `thigh`, `shin` and `foot` per leg (`_L`/`_R`). No animations and no
  morph targets: the viewer poses the joints and changes the build slightly in its shader
  (`frontend/src/atlas-shape.js`). The figure represents the athlete, it does not measure anyone.

| file | bytes | texture |
| --- | ---: | ---: |
| `atlas-male.a72001cc.glb` | 1,386,892 | 126,636 (524×1536 WebP) |

## Historical note

The earlier `body.d736859b.glb`, a single male figure built from MakeHuman CC0 assets, and its
bundled CC0 licence text were removed from the repository on November 20, 2026. They remain in the
Git history.
