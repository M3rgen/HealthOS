/** Test the engine's capability with the temporary context released, like the basemap probe. */
const hasWebgl2 = page => page.evaluate(() => {
  const gl = document.createElement('canvas').getContext('webgl2');
  gl?.getExtension('WEBGL_lose_context')?.loseContext();
  return Boolean(gl);
});

module.exports = { hasWebgl2 };
