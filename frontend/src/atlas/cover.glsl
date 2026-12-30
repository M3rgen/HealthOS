// Shared by the compositing pass and the stripes. Coordinates use the figure's height as the unit
// (p.y: 0 at the floor, 1 at the top of the view) so the stripes keep their proportions.
// cover() is 1 where the figure is hidden: the opening edge rises from the feet to reveal it,
// the closing edge rises after it to cover it again, both with a ragged, seeded edge.
uniform sampler2D form;
uniform vec2 ratio;
uniform float closing, opening, density;
float cover(vec2 p, float seed) {
  float scale = 1. - .73 * smoothstep(.64, .79, p.y);
  float y = p.y + scale * (.020 * sin(35. * p.x + 4. * p.y) + .014 * sin(87. * p.x - 3. * p.y) + .054 * (seed - .5));
  y += .010 * (1. - smoothstep(.030, .076, abs(p.x))) * smoothstep(.73, .79, p.y);
  float d = .048 * scale;
  return 1. - smoothstep(y - d, y + d, opening) * (1. - smoothstep(y - d, y + d, closing));
}
