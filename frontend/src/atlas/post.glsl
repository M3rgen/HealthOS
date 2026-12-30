// The compositing pass: the offscreen figure, cut away where the stripes cover it. Region
// lights are compiled in at REGION, before the cut, in a second material (atlas-region.js).
uniform vec3 screenInk, screenPeak;
uniform float screenOn;
varying vec2 coord;
void main() {
  vec4 pixel = texture2D(form, coord);
  vec2 p = (coord - .5) * ratio + vec2(0., .5);
  float seed = fract(sin(dot(floor(p * vec2(density * 1.6, density * .43)), vec2(12.9898, 78.233))) * 43758.5453);
  float mask = cover(p, seed);
  if (screenOn > 0. && pixel.a > 0.) {
    float light = dot(pixel.rgb, vec3(.2126, .7152, .0722)) / pixel.a;
    float peak = clamp((light - .64) / .36, 0., 1.);
    pixel.rgb = pixel.a * mix(screenInk * clamp((light - .028) / .612, 0., 1.), screenPeak, peak * sqrt(peak));
  }
  #ifdef REGION
  /*REGION*/
  #endif
  gl_FragColor = pixel * (1. - mask);
}
