// Benchmark-only DLL. Synchronization and readback below are for measurement
// and image comparisons; neither is called by the player.
#include "../native/motion.h"
#include <dxgi1_4.h>
#include <string>
#include <vector>
#include <stdexcept>
#include <chrono>
#include <thread>
#include <memory>
using Microsoft::WRL::ComPtr;
static std::string error;
static void check(HRESULT hr,const char* where) {
    if(FAILED(hr)) {
        char text[200]; std::snprintf(text,sizeof(text),"%s failed: %08x",where,(unsigned)hr);
        throw std::runtime_error(text);
    }
}
struct Bench {
    UINT w,h;
    GcMotion motion;
    ComPtr<ID3D11Device> dev;
    ComPtr<ID3D11DeviceContext> ctx;
    ComPtr<ID3D11Texture2D> a,b,out,staging;
    ComPtr<ID3D11ShaderResourceView> av,bv;
    ComPtr<ID3D11UnorderedAccessView> uav;
    ComPtr<ID3D11ComputeShader> warp;
    ComPtr<ID3D11Buffer> params;
    ComPtr<ID3D11SamplerState> linear;
    ComPtr<ID3D11Query> disjoint,q0,q1,q2;
    char adapter[200]={};
    Bench(UINT width,UINT height):w(width),h(height) {
        ComPtr<IDXGIFactory1> f; check(CreateDXGIFactory1(IID_PPV_ARGS(f.GetAddressOf())),"DXGI");
        ComPtr<IDXGIAdapter1> selected;
        for(UINT n=0;;n++) {
            ComPtr<IDXGIAdapter1> candidate;
            if(f->EnumAdapters1(n,candidate.GetAddressOf())==DXGI_ERROR_NOT_FOUND)break;
            DXGI_ADAPTER_DESC1 d={};check(candidate->GetDesc1(&d),"GetDesc");
            if(d.VendorId==0x10de) {
                selected=candidate; WideCharToMultiByte(CP_UTF8,0,d.Description,-1,adapter,sizeof(adapter),nullptr,nullptr);break;
            }
        }
        D3D_FEATURE_LEVEL lvl;
        check(D3D11CreateDevice(selected.Get(),selected?D3D_DRIVER_TYPE_UNKNOWN:D3D_DRIVER_TYPE_HARDWARE,
              nullptr,0,nullptr,0,D3D11_SDK_VERSION,dev.GetAddressOf(),&lvl,ctx.GetAddressOf()),"create D3D11");
        check(motion.init(dev.Get()),"motion.init");
        D3D11_TEXTURE2D_DESC d={};d.Width=w;d.Height=h;d.MipLevels=1;d.ArraySize=1;
        d.Format=DXGI_FORMAT_R16_UNORM;d.SampleDesc.Count=1;d.BindFlags=D3D11_BIND_SHADER_RESOURCE;
        check(dev->CreateTexture2D(&d,nullptr,a.GetAddressOf()),"A");
        check(dev->CreateTexture2D(&d,nullptr,b.GetAddressOf()),"B");
        check(dev->CreateShaderResourceView(a.Get(),nullptr,av.GetAddressOf()),"srvA");
        check(dev->CreateShaderResourceView(b.Get(),nullptr,bv.GetAddressOf()),"srvB");
        d.Format=DXGI_FORMAT_R32_FLOAT;d.BindFlags=D3D11_BIND_UNORDERED_ACCESS;
        check(dev->CreateTexture2D(&d,nullptr,out.GetAddressOf()),"out");
        check(dev->CreateUnorderedAccessView(out.Get(),nullptr,uav.GetAddressOf()),"uav");
        d.Usage=D3D11_USAGE_STAGING;d.BindFlags=0;d.CPUAccessFlags=D3D11_CPU_ACCESS_READ;
        check(dev->CreateTexture2D(&d,nullptr,staging.GetAddressOf()),"staging");
        D3D11_BUFFER_DESC bd={};bd.ByteWidth=16;bd.BindFlags=D3D11_BIND_CONSTANT_BUFFER;
        check(dev->CreateBuffer(&bd,nullptr,params.GetAddressOf()),"cbuffer");
        D3D11_SAMPLER_DESC sd={};sd.Filter=D3D11_FILTER_MIN_MAG_MIP_LINEAR;
        sd.AddressU=sd.AddressV=sd.AddressW=D3D11_TEXTURE_ADDRESS_CLAMP;
        sd.MaxLOD=D3D11_FLOAT32_MAX;sd.ComparisonFunc=D3D11_COMPARISON_NEVER;
        check(dev->CreateSamplerState(&sd,linear.GetAddressOf()),"sampler");
        std::string code=std::string(GC_WARP_HLSL)+R"(
        Texture2D<float> prev:register(t0),next:register(t1);
        RWTexture2D<float> result:register(u0);
        SamplerState ls:register(s0);
        cbuffer P:register(b0){float t;float3 reserved;}
        [numthreads(8,8,1)]void main(uint3 id:SV_DispatchThreadID){
            uint w,h; result.GetDimensions(w,h); if(any(id.xy>=uint2(w,h)))return;
            float2 size=float2(w,h), uv=(id.xy+.5)/size,a,b; float factor;
            warpUV(uv,t,size,a,b,factor);
            result[id.xy]=lerp(prev.SampleLevel(ls,a,0),next.SampleLevel(ls,b,0),factor)*65535./64.;
        })";
        ComPtr<ID3DBlob> compiled,log;
        HRESULT hr=D3DCompile(code.c_str(),code.size(),"bench",nullptr,nullptr,"main","cs_5_0",D3DCOMPILE_OPTIMIZATION_LEVEL3,0,compiled.GetAddressOf(),log.GetAddressOf());
        if(FAILED(hr)&&log) throw std::runtime_error((char*)log->GetBufferPointer());
        check(hr,"warp compile"); check(dev->CreateComputeShader(compiled->GetBufferPointer(),compiled->GetBufferSize(),nullptr,warp.GetAddressOf()),"warp");
        D3D11_QUERY_DESC q={};q.Query=D3D11_QUERY_TIMESTAMP_DISJOINT;
        check(dev->CreateQuery(&q,disjoint.GetAddressOf()),"query");
        q.Query=D3D11_QUERY_TIMESTAMP;
        for(auto p:{q0.GetAddressOf(),q1.GetAddressOf(),q2.GetAddressOf()})check(dev->CreateQuery(&q,p),"timestamp");
    }
    template<class T> void get(ID3D11Query* q,T& out) {
        auto end=std::chrono::steady_clock::now()+std::chrono::seconds(8);
        HRESULT hr;
        while((hr=ctx->GetData(q,&out,sizeof(out),0))==S_FALSE) {
            if(std::chrono::steady_clock::now()>end)throw std::runtime_error("GPU timeout");
            SwitchToThread();
        }
        check(hr,"query read");
    }
    void run(const unsigned short* pa,const unsigned short* pb,const float* steps,int count,float* outcpu,double* times) {
        ctx->UpdateSubresource(a.Get(),0,nullptr,pa,w*2,0);
        ctx->UpdateSubresource(b.Get(),0,nullptr,pb,w*2,0);
        ctx->Begin(disjoint.Get());ctx->End(q0.Get());
        check(motion.prepare(ctx.Get(),av.Get(),bv.Get(),w,h),"motion.prepare");
        ctx->End(q1.Get());
        ID3D11ShaderResourceView* srvs[]={av.Get(),bv.Get(),nullptr,nullptr,motion.field()};
        ctx->CSSetShaderResources(0,5,srvs);ctx->CSSetUnorderedAccessViews(0,1,uav.GetAddressOf(),nullptr);
        ctx->CSSetSamplers(0,1,linear.GetAddressOf());
        ctx->CSSetShader(warp.Get(),nullptr,0);ctx->CSSetConstantBuffers(0,1,params.GetAddressOf());
        for(int i=0;i<count;i++){
            float p[]={steps[i],0,0,0};ctx->UpdateSubresource(params.Get(),0,nullptr,p,0,0);
            ctx->Dispatch((w+7)/8,(h+7)/8,1);
        }
        ctx->End(q2.Get());ctx->End(disjoint.Get());
        ID3D11ShaderResourceView* ns[5]={};ID3D11UnorderedAccessView* nu=nullptr;
        ctx->CSSetShaderResources(0,5,ns);ctx->CSSetUnorderedAccessViews(0,1,&nu,nullptr);
        if(outcpu){
            ctx->CopyResource(staging.Get(),out.Get()); D3D11_MAPPED_SUBRESOURCE m={};
            check(ctx->Map(staging.Get(),0,D3D11_MAP_READ,0,&m),"readback");
            for(UINT y=0;y<h;y++) std::memcpy(outcpu+y*w,(char*)m.pData+y*m.RowPitch,w*4);
            ctx->Unmap(staging.Get(),0);
        }
        D3D11_QUERY_DATA_TIMESTAMP_DISJOINT d;get(disjoint.Get(),d);
        if(d.Disjoint)throw std::runtime_error("disjoint GPU timestamps");
        UINT64 x,y,z;get(q0.Get(),x);get(q1.Get(),y);get(q2.Get(),z);
        times[0]=1000.0*(y-x)/d.Frequency;times[1]=1000.0*(z-y)/d.Frequency;
    }
};
extern "C" {
__declspec(dllexport) void* gc_open(unsigned w,unsigned h) {
    try {return new Bench(w,h);} catch(const std::exception& e){error=e.what();return nullptr;}
}
__declspec(dllexport) int gc_run(Bench* b,const unsigned short* a,const unsigned short* c,const float* t,int n,float* im,double* ms){
    try{b->run(a,c,t,n,im,ms);return 1;}catch(const std::exception& e){error=e.what();return 0;}
}
__declspec(dllexport) const char* gc_err(){return error.c_str();}
__declspec(dllexport) const char* gc_adapter(Bench* b){return b->adapter;}
__declspec(dllexport) unsigned long long gc_vram(Bench* b) {
    ComPtr<IDXGIDevice> d; ComPtr<IDXGIAdapter> a; ComPtr<IDXGIAdapter3> a3;
    if(FAILED(b->dev.As(&d)) || FAILED(d->GetAdapter(a.GetAddressOf())) ||
       FAILED(a.As(&a3))) return 0;
    DXGI_QUERY_VIDEO_MEMORY_INFO info={};
    if(FAILED(a3->QueryVideoMemoryInfo(0,DXGI_MEMORY_SEGMENT_GROUP_LOCAL,&info)))return 0;
    return info.CurrentUsage;
}
__declspec(dllexport) void gc_close(Bench* b){delete b;}
}
