#pragma once

// StaticMesh 数据验证、打包与资产创建接口。

#include "CoreMinimal.h"
#include "RdcTypes.h"

class UMaterialInterface;
class UStaticMesh;

// ============================================================================
// StaticMesh 构建器声明
// ============================================================================

class FRdcStaticMeshBuilder
{
public:
	// 合并同一 draw 的所有 instances 为一个 mesh。
	// 从导出数据构建 UE MeshDescription。
	static bool BuildMeshData(
		const FRdcMeshDesc& MeshDesc,
		const FRdcMeshData& MeshData,
		const FRdcShaderLayoutDesc* ShaderLayout,
		FRdcStaticMeshBuildData& OutBuildData
	);

	// 创建或更新 StaticMesh 资产。
	static UStaticMesh* CreateStaticMeshAsset(
		const FRdcStaticMeshBuildData& BuildData,
		const FString& AssetRootPath,
		UMaterialInterface* PreviewMaterial
	);
};
