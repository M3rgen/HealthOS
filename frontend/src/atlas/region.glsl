vec2 q=vec2(p.x*bodyFrame.x,(p.y-.5)*bodyFrame.y+bodyFrame.z);
float h=q.y;
float x=q.x;
float px=bodyFrame.w;
float zone=0., glint=0., ambient=0.;
float luma=dot(pixel.rgb,vec3(.2126, .7152, .0722))/max(.001,pixel.a);
if(regionKind<.5){
 float backFoot=smoothstep(-.012,.013,x);
 float stride=fract(clockT*(.54+.15*signalLevel)+.5*backFoot);
 float localH=h-.044*backFoot;
 float roll=smoothstep(0.,.32,stride)*(1.-smoothstep(.32,.93,stride));
 float wave=1.-smoothstep(.003,.051,abs(localH-(.013+.089*stride)));
 float shoes=1.-smoothstep(.063,.155,localH);
 zone=shoes*(.69+.17*signalLevel+.14*roll);
 glint=.28*roll+.58*wave;
 vec2 sole=vec2((x-mix(-.037,.044,backFoot))*.82,(localH-.024)*1.48);
 ambient=(.32+.54*roll)*(1.-smoothstep(.01,.079,length(sole)));
 if(trendStrength>0.){
  zone=shoes*trendStrength;
  glint=.32;
  ambient=.72*trendStrength*(1.-smoothstep(.01,.079,length(sole)));
 }
}else if(regionKind<1.5){
 float breath=.5+.5*cos(clockT*2.35);
 vec2 center=vec2(x-.003,(h-.887)*.85);
 float radius=length(center);
 float hair=smoothstep(.783,.86,h)*(1.-smoothstep(.976,1.012,h));
 float face=smoothstep(.022,.067,length(vec2(x-.015,h-.888)));
 zone=hair*(.20+.80*face)*(.87+.13*signalLevel);
 glint=.26+.5*breath;
 ambient=(1.-smoothstep(.044,.144,radius))*(.74+.26*breath);
}else{
 float phase=fract(clockT*signalLevel+.055);
 float beat=1.-smoothstep(.0,.155,abs(phase-.16));
 float echo=1.-smoothstep(.0,.16,abs(phase-.393));
 float r=length(vec2(x-.024,h-.716));
 float wave=(1.-smoothstep(.0,max(.004,px*1.35),abs(r-.013-.053*phase)))*(1.-phase);
 zone=1.-smoothstep(.014,.073,r);
 glint=.36*beat+.16*echo+.91*wave;
 ambient=(1.-smoothstep(.045,.127,r))*(.44+.4*beat);
}
if(zone>.001||ambient>.001){
 vec2 d=vec2(max(.0038,px*1.35))/bodyFrame.xy/ratio;
 vec2 u=d*vec2(1.,-1.);
 float surround=.25*(texture2D(form,coord+d).a+texture2D(form,coord-d).a+
               texture2D(form,coord+u).a+texture2D(form,coord-u).a);
 float edge=clamp(2.45*(1.-surround),0.,1.);
 vec3 shaded=regionCore*(.36+.86*luma)+vec3(.14*pow(clamp(luma,0.,1.),3.));
 vec3 lit=mix(shaded,regionInk,.08+.29*glint+.17*(1.-luma));
 float concentration=zone*(.64+.24*smoothstep(.36,.90,luma));
 pixel.rgb=mix(pixel.rgb,lit*pixel.a,concentration);
 pixel.rgb=mix(pixel.rgb,regionInk*pixel.a,edge*zone*.83);
 if(regionKind>1.5){
  float r=length(vec2(x-.024,h-.716));
  float core=1.-smoothstep(.002,max(.012,px*2.7),r);
  pixel.rgb=mix(pixel.rgb,regionInk*pixel.a,core*.82);
 }
 float haze=(.28*ambient+surround*zone*.68)*(1.-pixel.a);
 pixel.rgb+=regionInk*haze;
 pixel.a+=haze;
}
