USE [shop]
GO
SET ANSI_NULLS ON
GO
CREATE TABLE [dbo].[Customers](
	[Id] [int] IDENTITY(1,1) NOT NULL,
	[Full Name] [nvarchar](max) NULL,
	[Code] [uniqueidentifier] NOT NULL CONSTRAINT [DF_Code] DEFAULT (newid()),
	[Total]  AS ([Id]*(2)) PERSISTED,
 CONSTRAINT [PK_Customers] PRIMARY KEY CLUSTERED ([Id] ASC) WITH (PAD_INDEX = OFF) ON [PRIMARY],
 CONSTRAINT [UQ_Code] UNIQUE NONCLUSTERED ([Code] ASC)
) ON [PRIMARY] TEXTIMAGE_ON [PRIMARY]
GO
CREATE TABLE [sales].[Orders]([OrderId] [bigint] NOT NULL PRIMARY KEY, [CustomerId] [int] NOT NULL, [Paid] [bit] NOT NULL)
CREATE TABLE #scratch (id int)
CREATE TABLE sales.OrderLines (
  OrderId bigint NOT NULL, LineNo int NOT NULL,
  Amount decimal(18, 2),
  PRIMARY KEY (OrderId, LineNo)
)
GO
ALTER TABLE [sales].[Orders] ADD  CONSTRAINT [DF_Paid]  DEFAULT ((0)) FOR [Paid]
GO
ALTER TABLE [sales].[Orders]  WITH CHECK ADD  CONSTRAINT [FK_Orders_Customers] FOREIGN KEY([CustomerId])
REFERENCES [dbo].[Customers] ([Id])
GO
ALTER TABLE [sales].[Orders] CHECK CONSTRAINT [FK_Orders_Customers]
GO
ALTER TABLE sales.OrderLines ADD FOREIGN KEY (OrderId) REFERENCES sales.Orders
ALTER TABLE sales.OrderLines ALTER COLUMN Amount decimal(19, 4) NOT NULL
ALTER TABLE sales.OrderLines ADD Note nvarchar(50) NULL, Flag bit
CREATE NONCLUSTERED INDEX [IX_Orders] ON [sales].[Orders]([CustomerId] ASC) INCLUDE ([Paid])
GO
EXEC sys.sp_addextendedproperty @name=N'MS_Description', @value=N'CREATE TABLE' , @level0type=N'SCHEMA'
GO
