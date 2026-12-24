page 50009 "IM Item Unit of Measure API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Item Unit of Measure';
    EntitySetCaption = 'Item Units of Measure';
    EntityName = 'itemUnitOfMeasure';
    EntitySetName = 'itemUnitsOfMeasure';
    ODataKeyFields = SystemId;
    SourceTable = "Item Unit of Measure";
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
                field(code; Rec.Code)
                {
                    Caption = 'Code';
                }
                field(quantityPerUnit; Rec."Qty. per Unit of Measure")
                {
                    Caption = 'Quantity per Unit';
                }
            }
        }
    }
}
