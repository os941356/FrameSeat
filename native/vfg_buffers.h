// D3D11 buffers shared with CUDA. Each uint stores one R10G10B10A2 pixel.
struct VfgBuffers {
    UINT width=0, height=0;
    std::array<ComPtr<ID3D11Buffer>,3> buffers;
    std::array<ComPtr<ID3D11UnorderedAccessView>,2> inputs;
    ComPtr<ID3D11ShaderResourceView> output;
    ComPtr<ID3D11ComputeShader> pack;
    ComPtr<ID3D11PixelShader> display;

    void init(ID3D11Device* dev, UINT w, UINT h) {
        width=w; height=h;
        D3D11_BUFFER_DESC desc{};
        desc.ByteWidth=w*h*4;
        desc.MiscFlags=D3D11_RESOURCE_MISC_BUFFER_STRUCTURED;
        desc.StructureByteStride=4;
        for(unsigned i=0;i<buffers.size();++i) {
            desc.BindFlags=i<2 ? D3D11_BIND_UNORDERED_ACCESS : D3D11_BIND_SHADER_RESOURCE;
            check(dev->CreateBuffer(&desc,nullptr,&buffers[i]),"VFG shared buffer");
            if(i<2) check(dev->CreateUnorderedAccessView(buffers[i].Get(),nullptr,&inputs[i]),"VFG input view");
            else check(dev->CreateShaderResourceView(buffers[i].Get(),nullptr,&output),"VFG output view");
        }
        std::string common(psSource);
        common.resize(common.find("float4 main("));
        auto cs=compile(common+R"(
RWStructuredBuffer<uint> packed:register(u0);
[numthreads(16,16,1)]
void main(uint3 id:SV_DispatchThreadID) {
    if(any(id.xy >= uint2(srcSize))) return;
    float2 uv=(float2(id.xy)+.5)/srcSize;
    uint3 c=uint3(round(sourceRGB(yA.Load(int3(id.xy,0)),sampleUV(uvA,uv,(uint)sitingA),rangeA)*1023));
    packed[id.y*(uint)srcSize.x+id.x]=c.x|(c.y<<10)|(c.z<<20)|0xc0000000;
})","cs_5_0");
        auto ps=compile(common+R"(
StructuredBuffer<uint> packed:register(t5);
float3 unpackPixel(int2 xy){
    xy=clamp(xy,int2(0,0),int2(srcSize)-1);
    uint c=packed[xy.y*(uint)srcSize.x+xy.x];
    return float3(c&1023,(c>>10)&1023,(c>>20)&1023)/1023.;
}
float4 main(float4 pos:SV_Position,float2 uv:TEXCOORD0):SV_Target {
    float2 xy=uv*srcSize-.5;
    int2 base=int2(floor(xy)); float2 f=frac(xy);
    float3 rgb=lerp(lerp(unpackPixel(base),unpackPixel(base+int2(1,0)),f.x),
                    lerp(unpackPixel(base+int2(0,1)),unpackPixel(base+1),f.x),f.y);
    return float4(pqOutput==0 ? toSDR(decodePQ(rgb)) : rgb,1);
})","ps_5_0");
        check(dev->CreateComputeShader(cs->GetBufferPointer(),cs->GetBufferSize(),nullptr,&pack),"VFG RGB pack");
        check(dev->CreatePixelShader(ps->GetBufferPointer(),ps->GetBufferSize(),nullptr,&display),"VFG output shader");
    }
};
