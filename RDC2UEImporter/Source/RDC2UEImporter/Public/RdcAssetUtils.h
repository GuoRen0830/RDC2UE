#pragma once

// 资产命名与包加载的公共工具，供纹理/数据纹理/材质三个模块复用。

#include "CoreMinimal.h"
#include "Misc/PackageName.h"
#include "UObject/Package.h"
#include "UObject/UObjectGlobals.h"

// ============================================================================
// 资产命名与路径工具
// ============================================================================

namespace RdcAssetUtils
{
	// 把非字母数字字符替换为下划线，得到合法的 UE 资产名；空串回退到 Fallback。
	// 规范化 UE 资产或路径名称。
	inline FString SanitizeName(FString Value, const TCHAR* Fallback)
	{
		for (int32 Index = 0; Index < Value.Len(); ++Index)
		{
			if (!FChar::IsAlnum(Value[Index]) && Value[Index] != TEXT('_'))
			{
				Value[Index] = TEXT('_');
			}
		}
		return Value.IsEmpty() ? FString(Fallback) : Value;
	}

	// "<Root>/<Name>"
	// 生成 UE Package 路径。
	inline FString MakePackageName(const FString& RootPath, const FString& AssetName)
	{
		return FString::Printf(TEXT("%s/%s"), *RootPath, *AssetName);
	}

	// "<Root>/<Name>.<Name>"
	// 生成 UE 对象路径。
	inline FString MakeObjectPath(const FString& RootPath, const FString& AssetName)
	{
		const FString PackageName = MakePackageName(RootPath, AssetName);
		return FString::Printf(TEXT("%s.%s"), *PackageName, *AssetName);
	}

	// 查找已存在的包，否则按需加载或新建，并完整加载后返回。
	// 加载或创建 UE Package。
	inline UPackage* LoadOrCreatePackage(const FString& PackageName)
	{
		UPackage* Package = FindPackage(nullptr, *PackageName);
		if (Package == nullptr && FPackageName::DoesPackageExist(PackageName))
		{
			Package = LoadPackage(nullptr, *PackageName, LOAD_None);
		}
		if (Package == nullptr)
		{
			Package = CreatePackage(nullptr, *PackageName);
		}
		if (Package != nullptr)
		{
			Package->FullyLoad();
		}
		return Package;
	}
}
