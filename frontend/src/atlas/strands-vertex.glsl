// The stripes: one instanced quad per cell of a staggered grid over the figure, plus free trails.
// A cell takes the neutral figure's colour and opacity from the silhouette pass. Leaving, the upper
// rows go first and every bar flows upward; arriving, the next athlete's crown rises through the
// bottom edge, then shoulders, torso and feet. No bar ever reverses.
uniform sampler2D silhouette;
uniform float time;
uniform vec3 streakCore, streakA, streakB, streakC, streakD;
attribute vec4 cell;
varying vec4 ink;
varying vec2 st;
void main() {
  float a = cell.z, b = cell.w;
  vec2 grid = vec2(density, density * .42);
  vec2 p = cell.xy / grid, pos;
  float flow, opacity, shade;
  float distanceFromSwap = abs(time);
  if (cell.y < 0.) {
    // Independent vertical trails show through the seam. They wrap outside the view, so nothing
    // flashes at the cycle edge.
    float alive = 1. - smoothstep(.16, .88, distanceFromSwap);
    if (alive < .001 || cell.x > density / 187.) { gl_Position = vec4(3., 3., 0., 1.); return; }
    float id = cell.x * 187. / density;
    float y = fract(a + time * (.82 + .53 * b)) * 1.12 - .06;
    float x = (id - .5) * (.19 + .067 * sin(3.14 * y));
    p = vec2(x, y);
    pos = p + vec2(.016 * sin(7. * y + 5. * b + time), 0.);
    opacity = alive * (.55 + .41 * b);
    flow = 1.;
    shade = .68;
  } else {
    p.y += (.11 * sin(p.x * 54.) + .07 * (a - .5)) / grid.y;
    vec2 sampleUV = (p - vec2(0., .5)) / ratio + .5;
    vec2 spread = vec2(.31 / grid.x / ratio.x, 0.);
    vec4 src = .5 * texture2D(silhouette, sampleUV)
      + .25 * (texture2D(silhouette, sampleUV - spread) + texture2D(silhouette, sampleUV + spread));
    shade = src.g;
    opacity = smoothstep(.22, .91, src.a) * smoothstep(0., .70, cover(p, a));
    opacity *= smoothstep(.040, .20, distanceFromSwap);
    if (opacity < .001 || p.y >= 1.) { gl_Position = vec4(3., 3., 0., 1.); return; }
    bool arriving = time >= 0.;
    float release = -1.19 + .38 * (1. - p.y) + .17 * (b - .5);
    float settle = .90 + .26 * (1. - p.y) + .14 * (a - .5);
    float tail = .116 + .255 * (a - .5);
    float lead = -.102 + .205 * (b - .5);
    float u = arriving ? clamp((settle - time) / (settle - lead), 0., 1.)
      : clamp((time - release) / (tail - release), 0., 1.);
    flow = smoothstep(0., .63, u);
    pos = p;
    pos.y += (arriving ? -1. : 1.) * 1.14 * u * u;
    pos.x += flow * (.021 * sin(4.5 * time + 5. * p.y + 6. * b) + .085 * (a - .5) - .21 * p.x);
  }
  float edge = smoothstep(.049, .139, abs(p.x) + .025 * (b - .5));
  vec3 warm = mix(streakA, streakB, a * .52);
  vec3 cool = mix(streakC, streakD, b);
  vec3 accent = p.x < 0. ? warm : cool;
  vec3 tint = mix(streakCore, streakB, smoothstep(.03, .113, abs(p.x)) * .86);
  tint = mix(tint, accent, edge * .94);
  tint *= .77 + .26 * shade + .20 * a;
  vec2 size = vec2(.51, .96) * mix(vec2(1.), vec2(.9, .77 + .48 * b), flow);
  float fade = smoothstep(0., .035, pos.y) * (1. - smoothstep(.96, 1., pos.y));
  ink = vec4(tint, opacity * fade * (1. - .15 * flow));
  st = uv;
  pos += position.xy * size / grid;
  gl_Position = vec4((pos - vec2(0., .5)) * 2. / ratio, 0., 1.);
}
