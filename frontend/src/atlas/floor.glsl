// The floor under the figure: a soft contact shadow, a halo and a thin ring in the floor ink. The
// contact shadow fades only while no figure stands on the floor (mid-transition).
uniform vec3 floorInk, contactInk;
uniform float contactStrength;
varying vec2 st;
void main() {
  vec2 v = (st - .5) * 2.;
  float contact = exp(-dot(v, v) * 9.);
  float ring = 1. - smoothstep(.003, .021, abs(length(v) - .57));
  float halo = exp(-dot(v, v) * 4.);
  gl_FragColor = vec4(mix(floorInk, contactInk, contact), contactStrength * clamp(.24 * halo + .64 * contact + .30 * ring, 0., 1.));
}
