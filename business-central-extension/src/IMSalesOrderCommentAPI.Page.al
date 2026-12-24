page 50012 "IM Sales Order Comment API"
{
    PageType = API;
    APIPublisher = 'inventarmind';
    APIGroup = 'planning';
    APIVersion = 'v1.0';
    EntityCaption = 'Sales Order Comment';
    EntitySetCaption = 'Sales Order Comments';
    EntityName = 'salesOrderComment';
    EntitySetName = 'salesOrderComments';
    ODataKeyFields = SystemId;
    SourceTable = "Sales Comment Line";
    SourceTableView = where("Document Type" = const(Order));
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
                field(orderNumber; Rec."No.")
                {
                    Caption = 'Order Number';
                }
                field(lineNumber; Rec."Line No.")
                {
                    Caption = 'Line Number';
                }
                field(comment; Rec.Comment)
                {
                    Caption = 'Comment';
                }
            }
        }
    }
}
