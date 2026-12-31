// Replaces three's opaque_fragment in the figure's unlit material. The photo texture is taken back
// to sRGB, mostly desaturated ("porcelain") and tinted with the theme's light ink; its dark side
// reflects the shadow ink. The figure is drawn into an offscreen target, composited in sRGB.
vec3 rgb = sRGBTransferOETF(vec4(outgoingLight, 1.)).rgb;
float l = dot(rgb, vec3(.2126, .7152, .0722));
vec3 col = mix(vec3(l), rgb, .35) * modelLight + modelShadow * .14 * (1. - l);
gl_FragColor = vec4(col, 1.);
