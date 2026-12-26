#if MODE == 0
Texture2D<float> A:register(t0),B:register(t1);
RWTexture2D<float2> dest:register(u0);
[numthreads(8,8,1)] void main(uint3 id:SV_DispatchThreadID) {
    uint w,h; dest.GetDimensions(w,h); if(any(id.xy>=uint2(w,h))) return;
    uint sw,sh; A.GetDimensions(sw,sh);
    float2 v=0;
    // Stratified 4-sample box for a 4x4 thumbnail pixel. Keep PQ values as
    // a perceptual motion proxy; full-resolution HDR samples are never reduced.
    [unroll] for(uint j=0;j<2;j++) [unroll] for(uint i=0;i<2;i++) {
        uint2 p=min(id.xy*4+uint2(2*i+(j&1),2*j+(i&1)),uint2(sw-1,sh-1));
        v+=float2(A.Load(int3(p,0)),B.Load(int3(p,0)));
    }
    dest[id.xy]=v*.25;
}
#elif MODE == 1
Texture2D<float2> src:register(t0);
RWTexture2D<float2> dest:register(u0);
[numthreads(8,8,1)] void main(uint3 id:SV_DispatchThreadID) {
    uint w,h;dest.GetDimensions(w,h);if(any(id.xy>=uint2(w,h)))return;
    uint sw,sh;src.GetDimensions(sw,sh);
    float2 v=0;[unroll] for(uint j=0;j<4;j++) [unroll]for(uint i=0;i<4;i++)
        v+=src.Load(int3(min(id.xy*4+uint2(i,j),uint2(sw-1,sh-1)),0));
    dest[id.xy]=v/16.0;
}
#else
Texture2D<float2> src:register(t0);
Texture2D<float4> seeds:register(t1);
RWTexture2D<float4> dest:register(u0);
float2 pix(int2 p,int2 maxPos){ return src.Load(int3(clamp(p,0,maxPos),0)); }
float cost(int2 center,int2 v,int2 maxPos,bool backward) {
    float sad=0;
    [unroll] for(int j=-2;j<=2;j++) [unroll] for(int i=-2;i<=2;i++) {
        int2 p=center+int2(i,j);
        float2 ab=pix(p,maxPos);
        float2 shifted=pix(p+v,maxPos);
        sad+=abs(backward?ab.y-shifted.x:ab.x-shifted.y);
    }
    return sad/25.0;
}
void candidate(int2 p,int2 v,int2 m,bool back,inout float best,inout int2 mv) {
    // Strict tie/penalty preserves stationary HUD and uniform sky.
    float c=cost(p,v,m,back)+.00010*(abs(v.x)+abs(v.y));
    if(c<best){best=c;mv=v;}
}
float2 estimate(int2 cell,int2 m,bool back){
    int2 c=cell*2+1, mv=0;
    float best=cost(c,0,m,back);
    if(best<.00035) return 0;
#if MODE == 2
    [loop] for(int y=-6;y<=6;y++) [loop] for(int x=-6;x<=6;x++)
        candidate(c,int2(x,y),m,back,best,mv);
    return (float2)mv;
#else
    // Try coarse matches from adjacent regions before refining the best match.
    // A narrow foreground silhouette may share a coarse cell with its background.
    uint sw,sh; seeds.GetDimensions(sw,sh);
    [unroll] for(int j=-1;j<=1;j++) [unroll] for(int i=-1;i<=1;i++){
        int2 index=clamp(cell/4+int2(i,j),0,int2(sw,sh)-1);
        float4 seed=seeds.Load(int3(index,0));
        candidate(c,(int2)(back?seed.zw:seed.xy)*4,m,back,best,mv);
    }
    int2 start=mv;
    [loop] for(int y=-2;y<=2;y++) [loop] for(int x=-2;x<=2;x++) {
        candidate(c,start+int2(x,y),m,back,best,mv);
        if(any(start!=0)) candidate(c,int2(x,y),m,back,best,mv);
    }
    if(best>.065) return float2(512,512);
    // Parabolic refinement in the quarter-resolution proxy allows sub-4px motion.
    float center=cost(c,mv,m,back);
    float lo=cost(c,mv-int2(1,0),m,back),hi=cost(c,mv+int2(1,0),m,back);
    float u=clamp(.5*(lo-hi)/max(1e-5,lo+hi-2*center),-.5,.5);
    lo=cost(c,mv-int2(0,1),m,back);hi=cost(c,mv+int2(0,1),m,back);
    float v=clamp(.5*(lo-hi)/max(1e-5,lo+hi-2*center),-.5,.5);
    if(center<.00010) return (float2)mv*4;
    return ((float2)mv+float2(u,v))*4;
#endif
}
[numthreads(8,8,1)] void main(uint3 id:SV_DispatchThreadID){
    uint w,h;dest.GetDimensions(w,h);if(any(id.xy>=uint2(w,h)))return;
    uint sw,sh;src.GetDimensions(sw,sh);
    int2 m=int2(sw,sh)-1;
    dest[id.xy]=float4(estimate(id.xy,m,false),estimate(id.xy,m,true));
}
#endif
