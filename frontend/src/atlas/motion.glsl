// Deform the actual skinned vertices. Both sides of the jacket/leg seams
// share the same position field, including along the thumb and sleeve.
float h = position.y / stature;
float sx = abs(position.x);
float waistBand = exp(-pow(abs(h-.585)/.080,2.0));
float pelvisBand = exp(-pow(abs(h-.492)/.076,2.0));
float shoulderBand = exp(-pow(abs(h-.746)/.060,2.0));
float upperLeg = smoothstep(.265,.40,h)*(1.-smoothstep(.425,.50,h));
float calf = smoothstep(.125,.22,h)*(1.-smoothstep(.22,.31,h));
float shape = (shapeData.x*waistBand+shapeData.y*pelvisBand
              +shapeData.z*shoulderBand)*(1.-smoothstep(.78,.844,h));
float line = min(sx,.132) * sign(position.x);
float limb = (shapeData.y*upperLeg + shapeData.z*calf)*(1.-smoothstep(.15,.193,sx));
transformed.x += line*shape + (position.x-(smoothstep(-.032,.032,position.x)-.5)*.162)*limb;
transformed.z += (position.z-.004)*(shape+limb);
transformed.y *= 1.+shapeData.w;
// The jacket cuffs and hem trail the arms. The fitted tee moves less.
float sleeve = smoothstep(.15,.211,sx) * smoothstep(.485,.548,h)*(1.-smoothstep(.646,.729,h));
float hem = (1.-smoothstep(.124,.164,sx))*exp(-pow(abs(h-hemY)/.034,2.));
float lift = fabric.x*hem + fabric.y*sleeve;
transformed.x += sign(position.x)*lift;
transformed.z += 1.4*lift;
transformed.y += lift*.62;
