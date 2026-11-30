page 50000 "ASN Shipment Allocation API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'logistics';
    APIVersion = 'v1.0';
    EntityCaption = 'Shipment Allocation';
    EntitySetCaption = 'Shipment Allocations';
    EntityName = 'shipmentAllocation';
    EntitySetName = 'shipmentAllocations';
    ODataKeyFields = SystemId;
    SourceTable = "ASN Shipment Allocation";
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    Extensible = false;
    DelayedInsert = true;

    layout
    {
        area(Content)
        {
            repeater(Group)
            {
                field(id; Rec.SystemId)
                {
                    Caption = 'Id';
                }
                field(sourceSystem; Rec."Source System")
                {
                    Caption = 'Source System';
                }
                field(sourceRecordId; Rec."Source Record ID")
                {
                    Caption = 'Source Record ID';
                }
                field(revision; Rec.Revision)
                {
                    Caption = 'Revision';
                }
                field(status; Rec.Status)
                {
                    Caption = 'Status';
                }
                field(purchaseOrderNumber; Rec."Purchase Order No.")
                {
                    Caption = 'Purchase Order Number';
                }
                field(purchaseLineNumber; Rec."Purchase Line No.")
                {
                    Caption = 'Purchase Line Number';
                }
                field(itemNumber; Rec."Item No.")
                {
                    Caption = 'Item Number';
                }
                field(variantCode; Rec."Variant Code")
                {
                    Caption = 'Variant Code';
                }
                field(unitOfMeasureCode; Rec."Unit of Measure Code")
                {
                    Caption = 'Unit of Measure Code';
                }
                field(shippedQuantity; Rec."Shipped Quantity")
                {
                    Caption = 'Shipped Quantity';
                }
                field(shipmentProvider; Rec."Shipment Provider")
                {
                    Caption = 'Shipment Provider';
                }
                field(shipmentReference; Rec."Shipment Reference")
                {
                    Caption = 'Shipment Reference';
                }
                field(containerNumber; Rec."Container No.")
                {
                    Caption = 'Container Number';
                }
                field(sourceDocumentReference; Rec."Source Document Reference")
                {
                    Caption = 'Source Document Reference';
                }
                field(observedAt; Rec."Observed At")
                {
                    Caption = 'Observed At';
                }
                field(lastModifiedDateTime; Rec.SystemModifiedAt)
                {
                    Caption = 'Last Modified';
                }
            }
        }
    }
}
