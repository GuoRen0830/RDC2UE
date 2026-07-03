// 在编辑器世界中为每个 draw 创建 StaticMesh Actor。
#include "RdcLevelSpawner.h"

#include "Components/StaticMeshComponent.h"
#include "Engine/StaticMesh.h"
#include "Engine/StaticMeshActor.h"
#include "Engine/World.h"

DEFINE_LOG_CATEGORY_STATIC(LogRdcLevelSpawner, Fatal, All);

// ============================================================================
// StaticMesh Actor 生成
// ============================================================================

// StaticMesh Actor 生成

// 在关卡中生成 StaticMesh Actor。
AStaticMeshActor* FRdcLevelSpawner::SpawnStaticMeshActor(
	UWorld* World,
	UStaticMesh* StaticMesh,
	const FRdcStaticMeshBuildData& BuildData,
	const FString& OutlinerRootFolder
)
{
	if (World == nullptr || StaticMesh == nullptr)
	{
		UE_LOG(
			LogRdcLevelSpawner,
			Warning,
			TEXT("[RDC2UE][Spawner] Cannot spawn actor. world=%s mesh=%s eid=%d"),
			World != nullptr ? TEXT("valid") : TEXT("null"),
			StaticMesh != nullptr ? TEXT("valid") : TEXT("null"),
			BuildData.EventId
		);
		return nullptr;
	}

	const FString ActorLabel = MakeRdcEntityName(
		BuildData.EventId,
		BuildData.InstanceCount
	);
	const FString ActorFolder = OutlinerRootFolder;

	FActorSpawnParameters SpawnParameters;
	SpawnParameters.SpawnCollisionHandlingOverride =
		ESpawnActorCollisionHandlingMethod::AlwaysSpawn;
	SpawnParameters.ObjectFlags |= RF_Transactional;

	AStaticMeshActor* MeshActor = World->SpawnActor<AStaticMeshActor>(
		AStaticMeshActor::StaticClass(),
		BuildData.Center,
		FRotator::ZeroRotator,
		SpawnParameters
	);

	if (MeshActor == nullptr)
	{
		UE_LOG(
			LogRdcLevelSpawner,
			Warning,
			TEXT("[RDC2UE][Spawner] Failed to spawn actor. eid=%d"),
			BuildData.EventId
		);
		return nullptr;
	}

	UStaticMeshComponent* MeshComponent = MeshActor->GetStaticMeshComponent();
	if (MeshComponent == nullptr)
	{
		UE_LOG(
			LogRdcLevelSpawner,
			Warning,
			TEXT("[RDC2UE][Spawner] Actor has no StaticMeshComponent. eid=%d"),
			BuildData.EventId
		);
		return nullptr;
	}

	MeshComponent->Modify();
	MeshComponent->SetStaticMesh(StaticMesh);
	MeshComponent->SetMobility(EComponentMobility::Static);

#if WITH_EDITOR
	MeshActor->SetActorLabel(ActorLabel);
	MeshActor->SetFolderPath(FName(*ActorFolder));
#endif

	return MeshActor;
}
