#pragma once
// GPU block matching on perceptual luma. Public interface used by the HDR presenter.
// No CPU reads, third-party inference runtime, weights or GPU/CPU interop.
#include <d3d11.h>
#include <d3dcompiler.h>
#include "motion_bytecode.h"
#include <wrl/client.h>
#include <cstdio>
#include <cstring>
#include <utility>

// Called by the presenter only for an intermediate timestamp. Motion is expressed
// in *source* pixels; each cell contains forward (A -> B) and backward (B -> A).
static const char GC_WARP_HLSL[] = R"(
Texture2D<float4> gcFlow : register(t4);
float4 gcVector(float2 pixel) {
    uint w,h; gcFlow.GetDimensions(w,h);
    int2 grid=int2(w,h)-1;
    float2 cell=pixel/8.0-.5;
    int2 origin=(int2)floor(cell);
    float2 fracCell=frac(cell);
    float4 anchor=gcFlow.Load(int3(clamp((int2)floor(cell+.5),0,grid),0));
    float4 acc=0; float2 total=0;
    [unroll] for(int j=0;j<2;j++) [unroll] for(int i=0;i<2;i++){
        float4 v=gcFlow.Load(int3(clamp(origin+int2(i,j),0,grid),0));
        float spatial=(i?fracCell.x:1-fracCell.x)*(j?fracCell.y:1-fracCell.y);
        // Only smooth neighbors on the same motion layer, independently per direction.
        float2 delta2=float2(dot(v.xy-anchor.xy,v.xy-anchor.xy),dot(v.zw-anchor.zw,v.zw-anchor.zw));
        float2 wt=spatial*saturate(1-delta2/64);
        acc+=v*wt.xxyy;total+=wt;
    }
    return acc/max(total.xxyy,.00001);
}
void warpUV(float2 uv, float t, float2 size, out float2 prevUV,
            out float2 nextUV, out float weight) {
    float2 px=uv*size;
    float4 base=gcVector(px);
    // One fixed-point iteration maps output-space coordinates into each source.
    float2 f=abs(base.x)<256 ? gcVector(px-t*base.xy).xy : base.xy;
    float2 b=abs(base.z)<256 ? gcVector(px-(1.0-t)*base.zw).zw : base.zw;
    bool validF=abs(f.x)<256.0, validB=abs(b.x)<256.0;
    prevUV=uv; nextUV=uv; weight=step(0.99999,t);
    if (!validF && !validB) return; // hold previous frame for an unreliable tile
    if (validF) prevUV=saturate(uv-t*f/size);
    if (validB) nextUV=saturate(uv-(1.0-t)*b/size);
    if (!validF) { weight=1.0; return; }
    if (!validB) { weight=0.0; return; }
    float errF=length(f+gcVector(prevUV*size+f).zw);
    float errB=length(b+gcVector(nextUV*size+b).xy);
    // Where the paths disagree, choose the better round trip instead of
    // averaging unrelated surfaces (double edges, subtitles, revealed pixels).
    if (length(f+b)>3.0 || errF>5.0 || errB>5.0) {
        weight=(abs(errF-errB)<1.0)?step(0.5,t):step(errB,errF);
    } else { weight=t; }
}
)";

class GcMotion {
    template<class T> using Ptr=Microsoft::WRL::ComPtr<T>;
    struct Surface {
        Ptr<ID3D11ShaderResourceView> srv;
        Ptr<ID3D11UnorderedAccessView> uav;
    };
    Ptr<ID3D11Device> device_;
    Ptr<ID3D11ComputeShader> shader_[4];
    Surface fine_, coarse_, seed_, field_;
    UINT w_=0,h_=0;
    static UINT ceilDiv(UINT a,UINT b) { return (a+b-1)/b; }
    HRESULT surface(UINT w,UINT h, DXGI_FORMAT format, Surface& dst) {
        D3D11_TEXTURE2D_DESC d={};
        d.Width=w; d.Height=h; d.MipLevels=1; d.ArraySize=1; d.Format=format;
        d.SampleDesc.Count=1; d.Usage=D3D11_USAGE_DEFAULT;
        d.BindFlags=D3D11_BIND_SHADER_RESOURCE|D3D11_BIND_UNORDERED_ACCESS;
        Ptr<ID3D11Texture2D> tex;
        HRESULT hr=device_->CreateTexture2D(&d,nullptr,tex.GetAddressOf());
        if(FAILED(hr)) return hr;
        Surface tmp;
        hr=device_->CreateShaderResourceView(tex.Get(),nullptr,tmp.srv.GetAddressOf());
        if(FAILED(hr)) return hr;
        hr=device_->CreateUnorderedAccessView(tex.Get(),nullptr,tmp.uav.GetAddressOf());
        if(SUCCEEDED(hr)) dst=std::move(tmp);
        return hr;
    }
    HRESULT resize(UINT w,UINT h) {
        if(w==w_ && h==h_) return S_OK;
        w_=h_=0;
        HRESULT hr=surface(ceilDiv(w,4),ceilDiv(h,4),DXGI_FORMAT_R32G32_FLOAT,fine_);
        if(SUCCEEDED(hr)) hr=surface(ceilDiv(w,16),ceilDiv(h,16),DXGI_FORMAT_R32G32_FLOAT,coarse_);
        if(SUCCEEDED(hr)) hr=surface(ceilDiv(w,32),ceilDiv(h,32),DXGI_FORMAT_R32G32B32A32_FLOAT,seed_);
        if(SUCCEEDED(hr)) hr=surface(ceilDiv(w,8),ceilDiv(h,8),DXGI_FORMAT_R32G32B32A32_FLOAT,field_);
        if(SUCCEEDED(hr)) { w_=w; h_=h; }
        return hr;
    }

public:
    HRESULT init(ID3D11Device* dev) {
        if(!dev) return E_INVALIDARG;
        device_=dev;
        for(int i=0;i<4;i++) {
            HRESULT hr=dev->CreateComputeShader(gcMotionBytecode[i].data,gcMotionBytecode[i].size,nullptr,
                                                 shader_[i].ReleaseAndGetAddressOf());
            if(FAILED(hr)) return hr;
        }
        return S_OK;
    }
    ID3D11ShaderResourceView* field() const { return field_.srv.Get(); }
    HRESULT prepare(ID3D11DeviceContext* ctx,ID3D11ShaderResourceView* a,
                    ID3D11ShaderResourceView* b,UINT w,UINT h) {
        if(!device_ || !ctx || !a || !b || !w || !h) return E_INVALIDARG;
        HRESULT hr=resize(w,h);if(FAILED(hr)) return hr;
        ID3D11ShaderResourceView* empty[2]={};
        ctx->PSSetShaderResources(4,1,empty);
        auto run=[&](int stage,Surface& out, UINT stride,ID3D11ShaderResourceView* x,
                     ID3D11ShaderResourceView* y=nullptr) {
            ID3D11ShaderResourceView* inputs[]={x,y};
            ID3D11UnorderedAccessView* output=out.uav.Get();
            ctx->CSSetShader(shader_[stage].Get(),nullptr,0);
            ctx->CSSetShaderResources(0,2,inputs);
            ctx->CSSetUnorderedAccessViews(0,1,&output,nullptr);
            ctx->Dispatch(ceilDiv(w,8*stride),ceilDiv(h,8*stride),1);
            output=nullptr;
            ctx->CSSetUnorderedAccessViews(0,1,&output,nullptr);
            ctx->CSSetShaderResources(0,2,empty);
        };
        run(0,fine_,4,a,b);
        run(1,coarse_,16,fine_.srv.Get());
        run(2,seed_,32,coarse_.srv.Get());
        run(3,field_,8,fine_.srv.Get(),seed_.srv.Get());
        ctx->CSSetShader(nullptr,nullptr,0);
        return S_OK;
    }
};
