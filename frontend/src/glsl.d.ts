// Vite's `?raw` imports: a file's text. The figure's shader chunks (atlas/*.glsl) come in this way.
declare module '*.glsl?raw' {
  const source: string;
  export default source;
}
