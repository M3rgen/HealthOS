// A bar with antialiased edges, whatever its size on screen.
varying vec4 ink;
varying vec2 st;
void main() {
  vec2 width = min(fwidth(st) * .62, vec2(.46));
  vec2 k = smoothstep(vec2(0.), width, min(st, 1. - st));
  gl_FragColor = vec4(ink.rgb, ink.a * k.x * k.y);
}
