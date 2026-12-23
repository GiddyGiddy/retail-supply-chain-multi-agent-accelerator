page 50003 "IM Stockkeeping Unit API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Location Planning Parameter';
    EntitySetCaption = 'Location Planning Parameters';
    EntityName = 'locationPlanningParameter';
    EntitySetName = 'locationPlanningParameters';
    ODataKeyFields = SystemId;
    SourceTable = "Stockkeeping Unit";
    Editable = false;
    InsertAllowed = false;
    ModifyAllowed = false;
    DeleteAllowed = false;
    Extensible = false;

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
                field(itemNumber; Rec."Item No.")
                {
                    Caption = 'Item Number';
                }
                field(locationCode; Rec."Location Code")
                {
                    Caption = 'Location Code';
                }
                field(variantCode; Rec."Variant Code")
                {
                    Caption = 'Variant Code';
                }
                field(safetyStockQuantity; Rec."Safety Stock Quantity")
                {
                    Caption = 'Safety Stock Quantity';
                }
            }
        }
    }
}
