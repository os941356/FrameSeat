// PS5 HDR10 preview: host P010 planes -> GPU Y/UV -> RGB10A2 PQ (or SDR).
// All D3D operations belong to the window/render thread.
#define NOMINMAX
#include <windows.h>
#include <d3d11.h>
#include <d3dcompiler.h>
#include <dxgi1_6.h>
#include <wrl/client.h>
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdio>
#include <limits>
#include <memory>
#include <stdexcept>
#include <string>
#include "motion.h"
#include "lan_p010.h"
using Microsoft::WRL::ComPtr;

namespace {
thread_local std::string error;
void check(HRESULT hr, const char* where) {
    if (FAILED(hr)) {
        char code[16]; std::snprintf(code,sizeof code,"0x%08lx", (unsigned long)hr);
        throw std::runtime_error(std::string(where) + ": " + code);
    }
}
ComPtr<ID3DBlob> compile(const std::string& src, const char* stage) {
    ComPtr<ID3DBlob> code, message;
    HRESULT hr = D3DCompile(src.data(),src.size(),nullptr,nullptr,nullptr,"main",stage,
                            D3DCOMPILE_OPTIMIZATION_LEVEL3,0,&code,&message);
    if (FAILED(hr) && message) throw std::runtime_error(static_cast<char*>(message->GetBufferPointer()));
    check(hr,"D3DCompile"); return code;
}
constexpr char vsSource[]=R"(
struct Vert { float4 pos : SV_Position; float2 uv : TEXCOORD0; };
Vert main(uint id:SV_VertexID) {
    Vert o; o.uv=float2((id<<1)&2,id&2);
    o.pos=float4(o.uv*float2(2,-2)+float2(-1,1),0,1); return o;
}
)";
constexpr char psSource[]=R"(
Texture2D<float> yA:register(t0), yB:register(t2);
Texture2D<float2> uvA:register(t1), uvB:register(t3);
SamplerState linearClamp:register(s0);
cbuffer RenderParams:register(b0) {
    float timeFraction, rangeA, rangeB, pqOutput;
    float2 srcSize; float sitingA, sitingB;
};
float2 sampleUV(Texture2D<float2> plane, float2 uv, uint flags) {
    // A centered 4:2:0 sample lies midway between its two luma centers.
    float2 shift=float2((flags & 4) ? .5 : 0, (flags & 2) ? .5 : 0) / srcSize;
    float2 chroma=plane.SampleLevel(linearClamp,uv+shift,0);
    // MF's unaligned U/V arrangement places V one luma row below U.
    if (!(flags & 1))
        chroma.y=plane.SampleLevel(linearClamp,uv+shift-float2(0,1/srcSize.y),0).y;
    return chroma;
}
float3 sourceRGB(float y,float2 chroma,float full) {
    if(pqOutput < 0) {
        float l=(255*y-(1-full)*16)/lerp(219.0,255.0,full);
        float2 c=(255*chroma-128)/lerp(224.0,255.0,full);
        if(pqOutput < -1.5)
            return saturate(float3(l+1.402*c.y,l-.344136*c.x-.714136*c.y,l+1.772*c.x));
        return saturate(float3(l+1.5748*c.y,l-.187324*c.x-.468124*c.y,l+1.8556*c.x));
    }
    float3 code=float3(y,chroma)*(65535.0/64.0);
    float l=(code.x-(1-full)*64)/lerp(876.0,1023.0,full);
    float2 c=(code.yz-512.0)/lerp(896.0,1023.0,full);
    return saturate(float3(l+1.4746*c.y,l-0.1645531*c.x-0.5713531*c.y,l+1.8814*c.x));
}
float3 decodePQ(float3 v) {
    float3 p=pow(saturate(v),1.0/78.84375);
    return pow(max(p-0.8359375,0.0)/max(18.8515625-18.6875*p,0.000001),1.0/0.1593017578125);
}
float3 encodePQ(float3 v) {
    float3 p=pow(saturate(v),0.1593017578125);
    return pow((0.8359375+18.8515625*p)/(1+18.6875*p),78.84375);
}
float3 toSDR(float3 normalizedBT2020) {
    // Relative to 100-nit SDR; luminance-preserving Reinhard shoulder.
    float3 v=normalizedBT2020*100.0;
    float L=dot(v,float3(.2627,.678,.0593));
    v/=1.0+L;
    float3 rgb=mul(float3x3(1.660491,-.587641,-.072850,-.124550,1.132900,-.008349,-.018151,-.100579,1.118730),v);
    rgb=saturate(rgb);
    return lerp(12.92*rgb,1.055*pow(rgb,1.0/2.4)-.055,step(.0031308,rgb));
}
float4 main(float4 pos:SV_Position, float2 uv:TEXCOORD0):SV_Target {
    float2 pA=uv,pB=uv; float blend=timeFraction;
    if(timeFraction>0 && timeFraction<1) warpUV(uv,timeFraction,srcSize,pA,pB,blend);
    float3 pq;
    if(blend<=0) pq=sourceRGB(yA.SampleLevel(linearClamp,pA,0),sampleUV(uvA,pA,(uint)sitingA),rangeA);
    else if(blend>=1) pq=sourceRGB(yB.SampleLevel(linearClamp,pB,0),sampleUV(uvB,pB,(uint)sitingB),rangeB);
    else {
        float3 a=sourceRGB(yA.SampleLevel(linearClamp,pA,0),sampleUV(uvA,pA,(uint)sitingA),rangeA);
        float3 b=sourceRGB(yB.SampleLevel(linearClamp,pB,0),sampleUV(uvB,pB,(uint)sitingB),rangeB);
        if(pqOutput<0) return float4(pow(lerp(pow(a,2.2),pow(b,2.2),blend),1.0/2.2),1);
        float3 light=lerp(decodePQ(a),decodePQ(b),blend);
        return float4(pqOutput>0?encodePQ(light):toSDR(light),1);
    }
    return float4(pqOutput!=0?pq:toSDR(decodePQ(pq)),1);
}
)";
struct Plane {
    ComPtr<ID3D11Texture2D> tex;
    ComPtr<ID3D11ShaderResourceView> view;
    void make(ID3D11Device* dev, UINT w, UINT h, DXGI_FORMAT fmt) {
        D3D11_TEXTURE2D_DESC desc{}; desc.Width=w; desc.Height=h; desc.Format=fmt;
        desc.MipLevels=desc.ArraySize=desc.SampleDesc.Count=1; desc.BindFlags=D3D11_BIND_SHADER_RESOURCE;
        desc.Usage=D3D11_USAGE_DEFAULT;
        check(dev->CreateTexture2D(&desc,nullptr,tex.ReleaseAndGetAddressOf()),"Allocate P010 plane");
        check(dev->CreateShaderResourceView(tex.Get(),nullptr,view.ReleaseAndGetAddressOf()),"Create plane SRV");
    }
};
struct Frame { Plane y,uv; bool full=false; unsigned siting=5; };
#include "vfg_buffers.h"
struct Query {
    ComPtr<ID3D11Query> disjoint,first,last;
    bool pending=false, motion=false;
};
struct DisplayTarget {
    HWND hwnd;
    int mode;
    bool pq=false, framePermit=false;
    ULONGLONG pollAt=0;
    HANDLE available=nullptr;
    UINT w=0,h=0;
    std::string state, outputDescription;
    ComPtr<ID3D11Device> dev; ComPtr<ID3D11DeviceContext> ctx;
    ComPtr<IDXGIFactory2> factory; ComPtr<IDXGISwapChain3> chain;
    ComPtr<ID3D11RenderTargetView> target;
    DisplayTarget(HWND window,int initialMode):hwnd(window),mode(initialMode){}
    ~DisplayTarget(){
        if(ctx) ctx->OMSetRenderTargets(0,nullptr,nullptr);
        if(available) CloseHandle(available);
        // A background model load can retain this D3D11 device beyond the HWND
        // renderer lifetime. Flush deferred destruction *after* releasing the
        // flip swap chain so a hot mode switch can create another on this HWND.
        target.Reset();
        chain.Reset();
        if(ctx) ctx->Flush();
    }
    void createChain(UINT width,UINT height) {
        DXGI_SWAP_CHAIN_DESC1 d{}; d.Width=width; d.Height=height;
        d.Format=DXGI_FORMAT_R10G10B10A2_UNORM; d.SampleDesc.Count=1;
        d.BufferUsage=DXGI_USAGE_RENDER_TARGET_OUTPUT; d.BufferCount=2; d.Scaling=DXGI_SCALING_STRETCH;
        d.SwapEffect=DXGI_SWAP_EFFECT_FLIP_DISCARD; d.AlphaMode=DXGI_ALPHA_MODE_IGNORE;
        d.Flags=DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT;
        ComPtr<IDXGISwapChain1> base;
        check(factory->CreateSwapChainForHwnd(dev.Get(),hwnd,&d,nullptr,nullptr,&base),"Create HDR swap chain");
        check(base.As(&chain),"Get IDXGISwapChain3"); factory->MakeWindowAssociation(hwnd,DXGI_MWA_NO_ALT_ENTER);
        check(chain->SetMaximumFrameLatency(1),"Set maximum present queue");
        w=width; h=height;
        createTarget(); updateOutput();
        available=chain->GetFrameLatencyWaitableObject();
    }
    bool canPresent(){
        if(!available || framePermit) return true;
        framePermit=WaitForSingleObject(available,0)==WAIT_OBJECT_0;
        return framePermit;
    }
    bool present(){
        HRESULT hr=chain->Present(1,DXGI_PRESENT_DO_NOT_WAIT);
        if(hr==DXGI_ERROR_WAS_STILL_DRAWING) return false;
        framePermit=false;
        check(hr,"Submit DXGI Present");
        return hr!=DXGI_STATUS_OCCLUDED;
    }
    void createTarget(){
        ComPtr<ID3D11Texture2D> buf; check(chain->GetBuffer(0,IID_PPV_ARGS(&buf)),"Back buffer");
        check(dev->CreateRenderTargetView(buf.Get(),nullptr,&target),"Back buffer view");
    }
    void updateOutput() {
        // DXGI factories are snapshots; monitors may move between adapters or change mode.
        if(!factory->IsCurrent()){
            ComPtr<IDXGIFactory2> fresh; check(CreateDXGIFactory1(IID_PPV_ARGS(&fresh)),"Refresh DXGI outputs");
            factory=fresh;
        }
        HMONITOR monitor=MonitorFromWindow(hwnd,MONITOR_DEFAULTTONEAREST);
        bool hdr=false;
        outputDescription="No matching DXGI monitor";
        for(UINT i=0;;++i){
            ComPtr<IDXGIAdapter1> a; if(FAILED(factory->EnumAdapters1(i,&a))) break;
            for(UINT j=0;;++j){
                ComPtr<IDXGIOutput> o; if(FAILED(a->EnumOutputs(j,&o)))break;
                ComPtr<IDXGIOutput6> advanced; DXGI_OUTPUT_DESC1 desc{};
                if(SUCCEEDED(o.As(&advanced)) && SUCCEEDED(advanced->GetDesc1(&desc)) && desc.Monitor==monitor) {
                    hdr=desc.ColorSpace==DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020;
                    char name[64]{}, info[256]{};
                    WideCharToMultiByte(CP_UTF8,0,desc.DeviceName,-1,name,sizeof name,nullptr,nullptr);
                    std::snprintf(info,sizeof info,"%s colorspace=%d outputBits=%u minNits=%.4f maxNits=%.2f fullFrameNits=%.2f",name,
                                  int(desc.ColorSpace),desc.BitsPerColor,desc.MinLuminance,desc.MaxLuminance,desc.MaxFullFrameLuminance);
                    outputDescription=info;
                }
            }
        }
        UINT flags=0;
        bool supports=SUCCEEDED(chain->CheckColorSpaceSupport(DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020,&flags))
                        && (flags&DXGI_SWAP_CHAIN_COLOR_SPACE_SUPPORT_FLAG_PRESENT);
        pq=mode<2 && hdr && supports;
        if(mode==1 && !pq) {
            state="Native HDR requires Windows HDR enabled on this display and a PQ-capable swap chain";
            throw std::runtime_error(state);
        }
        check(chain->SetColorSpace1(pq?DXGI_COLOR_SPACE_RGB_FULL_G2084_NONE_P2020:
                                    DXGI_COLOR_SPACE_RGB_FULL_G22_NONE_P709),"Set swap-chain color space");
        state=mode>=3?"SDR / Rec.709":pq?"HDR10/PQ BT.2020 (RGB10A2)":mode==2?"SDR tone mapped (selected)":"SDR tone mapped (Windows HDR off or PQ unavailable)";
        pollAt=GetTickCount64()+1000;
    }
    void resize(UINT width,UINT height){
        if(!width||!height||(w==width&&h==height))return;
        ctx->OMSetRenderTargets(0,nullptr,nullptr);target.Reset();
        check(chain->ResizeBuffers(0,width,height,DXGI_FORMAT_UNKNOWN,DXGI_SWAP_CHAIN_FLAG_FRAME_LATENCY_WAITABLE_OBJECT),"Resize HDR swap chain");
        w=width;h=height;createTarget();updateOutput();
    }
};
#include "lan_output.h"
struct Preview : DisplayTarget {
    std::unique_ptr<LanOutput> lan;
    std::unique_ptr<DisplayTarget> mirror;
    std::string mirrorError;
    bool ready=false, pair=false, prepared=false, priorNeeded=true, timing=true;
    UINT sw=0,sh=0; int current=0; unsigned sourceSiting=5;
    double gpuMs=-1,motionMs=-1; unsigned timingSerial=0,motionSerial=0;
    std::array<Frame,2> frames;
    std::array<Query,8> queries; size_t queryIndex=0;
    ComPtr<ID3D11VertexShader> vs; ComPtr<ID3D11PixelShader> ps;
    ComPtr<ID3D11Buffer> params; ComPtr<ID3D11SamplerState> sampler;
    std::unique_ptr<GcMotion> motion;
    std::unique_ptr<VfgBuffers> vfg;
    bool packedPair=false;
    Preview(HWND window,int initialMode):DisplayTarget(window,initialMode){}
    ~Preview() {
        if(ctx) ctx->ClearState();
    }
    void init(UINT width,UINT height) {
        check(CreateDXGIFactory1(IID_PPV_ARGS(&factory)),"Create DXGI factory");
        ComPtr<IDXGIFactory6> recent; ComPtr<IDXGIAdapter1> adapter;
        if(SUCCEEDED(factory.As(&recent))) recent->EnumAdapterByGpuPreference(
            0,DXGI_GPU_PREFERENCE_HIGH_PERFORMANCE,IID_PPV_ARGS(&adapter));
        D3D_FEATURE_LEVEL level; D3D_FEATURE_LEVEL requested[]={D3D_FEATURE_LEVEL_11_0};
        check(D3D11CreateDevice(adapter.Get(),adapter?D3D_DRIVER_TYPE_UNKNOWN:D3D_DRIVER_TYPE_HARDWARE,
              nullptr,D3D11_CREATE_DEVICE_BGRA_SUPPORT,requested,1,D3D11_SDK_VERSION,&dev,&level,&ctx),"Create D3D11 device");
        createChain(width,height);
        auto vb=compile(vsSource,"vs_5_0"),pb=compile(std::string(GC_WARP_HLSL)+psSource,"ps_5_0");
        check(dev->CreateVertexShader(vb->GetBufferPointer(),vb->GetBufferSize(),nullptr,&vs),"Vertex shader");
        check(dev->CreatePixelShader(pb->GetBufferPointer(),pb->GetBufferSize(),nullptr,&ps),"Pixel shader");
        D3D11_BUFFER_DESC b{}; b.ByteWidth=32;b.BindFlags=D3D11_BIND_CONSTANT_BUFFER;
        check(dev->CreateBuffer(&b,nullptr,&params),"Render constants");
        D3D11_SAMPLER_DESC s{}; s.Filter=D3D11_FILTER_MIN_MAG_MIP_LINEAR;
        s.AddressU=s.AddressV=s.AddressW=D3D11_TEXTURE_ADDRESS_CLAMP;s.MaxLOD=D3D11_FLOAT32_MAX;s.ComparisonFunc=D3D11_COMPARISON_NEVER;
        check(dev->CreateSamplerState(&s,&sampler),"Linear clamp sampler");
        for(auto& q:queries) {
            D3D11_QUERY_DESC qd{D3D11_QUERY_TIMESTAMP_DISJOINT,0};
            check(dev->CreateQuery(&qd,&q.disjoint),"GPU frequency query"); qd.Query=D3D11_QUERY_TIMESTAMP;
            check(dev->CreateQuery(&qd,&q.first),"Start timestamp");check(dev->CreateQuery(&qd,&q.last),"End timestamp");
        }

    }
    void upload(const void* y, UINT yp,const void* uv,UINT uvp,UINT width,UINT height,bool full){
        const bool nv12=mode>=3;
        const UINT minPitch=width*(nv12?1:2);
        if(!y||!uv||width<2||height<2||width>16384||height>16384||(width%2)||(height%2)||yp<minPitch||uvp<minPitch)
            throw std::runtime_error("Invalid P010 planes, dimensions or row strides");
        if(sw!=width||sh!=height){
            sw=width;sh=height;frames={};ready=false;current=0;motion.reset();
        }
        pair=priorNeeded&&ready; if(pair) current^=1;
        auto& f=frames[current];
        if(!f.y.tex){
            f.y.make(dev.Get(),sw,sh,nv12?DXGI_FORMAT_R8_UNORM:DXGI_FORMAT_R16_UNORM);
            f.uv.make(dev.Get(),sw/2,sh/2,nv12?DXGI_FORMAT_R8G8_UNORM:DXGI_FORMAT_R16G16_UNORM);
        }
        ctx->UpdateSubresource(f.y.tex.Get(),0,nullptr,y,yp,0);
        ctx->UpdateSubresource(f.uv.tex.Get(),0,nullptr,uv,uvp,0);
        f.full=full;f.siting=sourceSiting;ready=true;prepared=false;packedPair=false;
    }
    Query* beginTiming(bool timesMotion) {
        if(!timing) return nullptr;
        auto& q=queries[queryIndex++%queries.size()];
        if(q.pending){
            D3D11_QUERY_DATA_TIMESTAMP_DISJOINT freq{}; UINT64 a=0,b=0;
            const UINT flag=D3D11_ASYNC_GETDATA_DONOTFLUSH;
            if(ctx->GetData(q.disjoint.Get(),&freq,sizeof freq,flag)!=S_OK ||
               ctx->GetData(q.first.Get(),&a,sizeof a,flag)!=S_OK ||
               ctx->GetData(q.last.Get(),&b,sizeof b,flag)!=S_OK)return nullptr;
            if(!freq.Disjoint && freq.Frequency && b>=a) {
                gpuMs=1000.0*double(b-a)/freq.Frequency; ++timingSerial;
                if(q.motion) {motionMs=gpuMs;++motionSerial;}
            }
            q.pending=false;
        }
        q.motion=timesMotion;ctx->Begin(q.disjoint.Get());ctx->End(q.first.Get());return &q;
    }
    void packVfg(void** resources) {
        if(!pair || !resources) throw std::runtime_error("VFG needs two source frames");
        if(!vfg || vfg->width!=sw || vfg->height!=sh) {
            auto fresh=std::make_unique<VfgBuffers>();
            fresh->init(dev.Get(),sw,sh); vfg=std::move(fresh);
        }
        for(int i=0;i<3;++i) resources[i]=vfg->buffers[i].Get();
        if(packedPair) return;
        ctx->CSSetShader(vfg->pack.Get(),nullptr,0);
        ctx->CSSetSamplers(0,1,sampler.GetAddressOf());
        ctx->CSSetConstantBuffers(0,1,params.GetAddressOf());
        for(int i=0;i<2;++i) {
            auto& frame=frames[i==0 ? current^1 : current];
            float data[]={0,float(frame.full),0,mode==3?-1.f:mode==4?-2.f:1.f,
                          float(sw),float(sh),float(frame.siting),0};
            ctx->UpdateSubresource(params.Get(),0,nullptr,data,0,0);
            ID3D11ShaderResourceView* src[]={frame.y.view.Get(),frame.uv.view.Get()};
            ctx->CSSetShaderResources(0,2,src);
            ctx->CSSetUnorderedAccessViews(0,1,vfg->inputs[i].GetAddressOf(),nullptr);
            ctx->Dispatch((sw+15)/16,(sh+15)/16,1);
        }
        ID3D11ShaderResourceView* noInputs[2]{};
        ID3D11UnorderedAccessView* noOutput=nullptr;
        ctx->CSSetShaderResources(0,2,noInputs);
        ctx->CSSetUnorderedAccessViews(0,1,&noOutput,nullptr);
        packedPair=true;
    }
    bool draw(float t, bool test=false, bool neural=false, bool lanOnly=false) {
        if(!ready) return false;
        if(lanOnly && (!lan || lan->count==LanOutput::capacity))return false;
        if(GetTickCount64()>=pollAt) updateOutput();
        if(!test && !lanOnly && !canPresent()) return false;
        bool intermediate=pair&&t>0&&t<1;
        auto& b=frames[current];auto& a=frames[pair?(current^1):current];
        if(!pair)t=1;
        // Shader creation can fail; do not leave an open timestamp query on that path.
        if(intermediate && !neural && !motion) {
            auto m=std::make_unique<GcMotion>();check(m->init(dev.Get()),"Motion shader setup");motion=std::move(m);
        }
        Query* query=lanOnly?nullptr:beginTiming(intermediate&&!prepared);
        if(intermediate&&!neural&&!prepared){
            HRESULT hr=motion->prepare(ctx.Get(),a.y.view.Get(),b.y.view.Get(),sw,sh);
            if(FAILED(hr) && query){ctx->End(query->last.Get());ctx->End(query->disjoint.Get());query->pending=true;}
            check(hr,"Estimate GPU motion");prepared=true;
        }
        const float colorMode=mode==3?-1.f:mode==4?-2.f:float(pq);
        float data[]={t,float(a.full),float(b.full),colorMode,float(sw),float(sh),float(a.siting),float(b.siting)};
        ctx->UpdateSubresource(params.Get(),0,nullptr,data,0,0);
        ID3D11ShaderResourceView* views[]={a.y.view.Get(),a.uv.view.Get(),b.y.view.Get(),b.uv.view.Get(),intermediate&&!neural?motion->field():nullptr};
        if(neural) ctx->PSSetShaderResources(5,1,vfg->output.GetAddressOf());
        ctx->PSSetShaderResources(0,5,views);
        ctx->PSSetSamplers(0,1,sampler.GetAddressOf());ctx->PSSetConstantBuffers(0,1,params.GetAddressOf());
        ctx->VSSetShader(vs.Get(),nullptr,0);ctx->PSSetShader(neural?vfg->display.Get():ps.Get(),nullptr,0);
        ctx->IASetInputLayout(nullptr);ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
        if(!lanOnly) renderTarget(w,h,target.Get());
        if(!lanOnly && mirror && !test && mirror->canPresent()){
            try {
                if(GetTickCount64()>=mirror->pollAt) mirror->updateOutput();
                data[3]=mode>=3 ? colorMode : float(mirror->pq);
                ctx->UpdateSubresource(params.Get(),0,nullptr,data,0,0);
                renderTarget(mirror->w,mirror->h,mirror->target.Get());
                mirror->present();
            } catch(const std::exception& e){
                mirrorError=e.what();
                mirror.reset();
            }
        }
        if(!test && lan && lan->requested>0 && lan->count<LanOutput::capacity){
            data[3]=mode>=3 ? colorMode : 0.f;
            ctx->UpdateSubresource(params.Get(),0,nullptr,data,0,0);
            renderTarget(LanOutput::width,LanOutput::height,lan->target.Get());
            lan->submit(ctx.Get(),intermediate);
            lan->requested=0;
        }
        ID3D11ShaderResourceView* none[6]{};ctx->PSSetShaderResources(0,6,none);
        if(query){ctx->End(query->last.Get());ctx->End(query->disjoint.Get());query->pending=true;}
        if(test||lanOnly)return true;
        return present();
    }
    void renderTarget(UINT w,UINT h,ID3D11RenderTargetView* target){
        ctx->OMSetRenderTargets(1,&target,nullptr);
        float scale=std::min(float(w)/sw,float(h)/sh);
        D3D11_VIEWPORT vp{(w-sw*scale)*.5f,(h-sh*scale)*.5f,sw*scale,sh*scale,0,1};
        float black[]={0,0,0,1};ctx->ClearRenderTargetView(target,black);
        ctx->RSSetViewports(1,&vp);ctx->Draw(3,0);
    }
    void setMirror(HWND window,UINT width,UINT height){
        if(!window){
            mirror.reset();
            mirrorError.clear();
            return;
        }
        if(!mirrorError.empty()) throw std::runtime_error(mirrorError);
        int outputMode=mode>=3 ? mode : mode==2 ? 2 : 0;
        if(!mirror || mirror->hwnd!=window){
            mirror.reset();
            auto next=std::make_unique<DisplayTarget>(window,outputMode);
            next->dev=dev; next->ctx=ctx; next->factory=factory;
            next->createChain(width,height);
            mirror=std::move(next);
        } else {
            if(mirror->mode!=outputMode){
                mirror->mode=outputMode; mirror->updateOutput();
            }
            mirror->resize(width,height);
        }
    }
    // Opt-in synthetic validation only; the live pipeline never maps its render target.
    void readPixel(float t,UINT x,UINT y,UINT* out,bool neural=false) {
        if(!out||x>=w||y>=h||!ready)throw std::runtime_error("Invalid test pixel");
        draw(t,true,neural);
        ComPtr<ID3D11Texture2D> buf,test;check(chain->GetBuffer(0,IID_PPV_ARGS(&buf)),"Test back buffer");
        D3D11_TEXTURE2D_DESC d{};buf->GetDesc(&d);d.Width=d.Height=1;d.Usage=D3D11_USAGE_STAGING;
        d.BindFlags=d.MiscFlags=0;d.CPUAccessFlags=D3D11_CPU_ACCESS_READ;
        check(dev->CreateTexture2D(&d,nullptr,&test),"Test staging");
        D3D11_BOX box{x,y,0,x+1,y+1,1};ctx->CopySubresourceRegion(test.Get(),0,0,0,0,buf.Get(),0,&box);
        D3D11_MAPPED_SUBRESOURCE m{};check(ctx->Map(test.Get(),0,D3D11_MAP_READ,0,&m),"Read test pixel");
        *out=*static_cast<const UINT*>(m.pData);ctx->Unmap(test.Get(),0);
    }
};
template<class F> int guarded(F f){try {f();return 1;} catch(const std::exception& e){error=e.what();return -1;}}
}
#define ABI extern "C" __declspec(dllexport)
ABI const char* hdr_error(){return error.c_str();}
ABI void* hdr_create(HWND hwnd,int w,int h,int mode){
    try{auto p=std::make_unique<Preview>(hwnd,mode);p->init(std::max(1,w),std::max(1,h));return p.release();}
    catch(const std::exception& e){error=e.what();return nullptr;}
}
ABI void hdr_free(Preview* p){delete p;}
ABI int hdr_lan_enable(Preview* p,int enable){return guarded([&]{
    if(!enable){p->lan.reset();return;}
    if(!p->lan){auto output=std::make_unique<LanOutput>();output->init(p->dev.Get());p->lan=std::move(output);}
});}
ABI void hdr_lan_slot(Preview* p,double stamp){if(p->lan)p->lan->requested=stamp;}
ABI int hdr_lan_draw(Preview* p,float t,int neural,double stamp){
    try{
        if(!p->lan) return 0;
        p->lan->requested=stamp;
        bool submitted=p->draw(t,false,neural!=0,true);
        p->lan->requested=0;
        return submitted?1:0;
    }catch(const std::exception& e){error=e.what();return -1;}
}
ABI int hdr_lan_map(Preview* p,void** pixels,UINT* pitch,double* stamp,int* generated){
    try{return p->lan?p->lan->map(p->ctx.Get(),pixels,pitch,stamp,generated):0;}
    catch(const std::exception& e){error=e.what();return -1;}
}
ABI void hdr_lan_consume(Preview* p){if(p->lan)p->lan->consume(p->ctx.Get());}
ABI int hdr_mirror(Preview* p,HWND hwnd,UINT w,UINT h){return guarded([&]{p->setMirror(hwnd,w,h);});}
ABI int hdr_resize(Preview* p,UINT w,UINT h){return guarded([&]{p->resize(w,h);});}
ABI int hdr_upload(Preview* p,const void* y,UINT yp,const void* uv,UINT uvp,UINT w,UINT h,int full){
    return guarded([&]{p->upload(y,yp,uv,uvp,w,h,full!=0);});
}
ABI int hdr_draw(Preview* p,float t){
    try{return p->draw(t)?1:0;}catch(const std::exception& e){error=e.what();return -1;}
}
ABI int hdr_vfg_pack(Preview* p,void** resources){return guarded([&]{p->packVfg(resources);});}
ABI int hdr_vfg_draw(Preview* p,float t){
    try{return p->draw(t,false,true)?1:0;}catch(const std::exception& e){error=e.what();return -1;}
}
ABI int hdr_vfg_pixel(Preview* p,float t,UINT x,UINT y,UINT* out){return guarded([&]{p->readPixel(t,x,y,out,true);});}
ABI const char* hdr_output(Preview* p){return p->state.c_str();}
ABI const char* hdr_description(Preview* p){return p->outputDescription.c_str();}
ABI int hdr_mode(Preview* p,int m){return guarded([&]{
    if((p->mode>=3)!=(m>=3)){p->frames={};p->ready=false;p->pair=false;p->prepared=false;}
    p->mode=m;p->updateOutput();
});}
ABI void hdr_chroma_siting(Preview* p,unsigned flags){p->sourceSiting=flags>0 && flags<=15 ? flags : 5;}
ABI void hdr_history(Preview* p,int on){
    if(p->priorNeeded!=bool(on)){p->priorNeeded=on;p->pair=false;p->ready=false;p->prepared=false;p->motion.reset();p->frames={};}
}
ABI void hdr_timing(Preview* p,int on){p->timing=on;}
ABI double hdr_gpu_ms(Preview* p){return p->gpuMs;}
ABI double hdr_motion_draw_ms(Preview* p){return p->motionMs;}
ABI unsigned hdr_gpu_serial(Preview* p){return p->timingSerial;}
ABI unsigned hdr_motion_serial(Preview* p){return p->motionSerial;}
ABI int hdr_present_stats(Preview* p,UINT* count,UINT* refresh,LONGLONG* timestamp){
    DXGI_FRAME_STATISTICS stats{};
    if(FAILED(p->chain->GetFrameStatistics(&stats))||!stats.PresentCount||!stats.SyncQPCTime.QuadPart)return 0;
    *count=stats.PresentCount;*refresh=stats.PresentRefreshCount;*timestamp=stats.SyncQPCTime.QuadPart;return 1;
}
ABI int hdr_pixel(Preview* p,float t,UINT x,UINT y,UINT* out){return guarded([&]{p->readPixel(t,x,y,out);});}
